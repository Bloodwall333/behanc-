"""BEHANC Whisper v6.28.94 - public avatar thumbnail fix, one-time read.

The public inline result never contains the secret. Only an authenticated
recipient can read the body via callback.answer(show_alert=True), at most 200
characters. The Telegram client presents this private alert with an OK button.
No direct messages, ephemeral group messages or long composer are used.
This is not end-to-end encryption: the service stores text on disk.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import html
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Any

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity,
                      InlineQueryResultArticle, InputTextMessageContent)
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler,
                          ChosenInlineResultHandler, CommandHandler,
                          InlineQueryHandler, MessageHandler, filters)

from ..behanc_v62862.presentation import preserve_content

LOG = logging.getLogger('behanc.whisper87')
VERSION = '6.28.94'
MAX_BODY = 32768  # Legacy DB compatibility; no new long messages accepted.
PART = 3500
DIR = 'behanc_whisper87'
ID_RE = re.compile(r'^[A-Za-z0-9_-]{20,30}$')
USERNAME_RE = re.compile(r'^@[A-Za-z][A-Za-z0-9_]{4,31}$')
TTL_READY = 7 * 86400
TTL_WRITING = 86400
# Queries are strictly limited: 256 characters in Telegram inline mode.
DIRECT_MAX_CHARS = 200  # Telegram callback alert maximum; UTF-8 length may be greater.



def _button(label: str, *, style: str | None = None, **kwargs):
    # PTB 22.8 supports api_kwargs for newer Bot API fields such as green buttons.
    return InlineKeyboardButton(label, api_kwargs=({'style': style} if style else None), **kwargs)


def _label(label: str) -> str:
    return html.escape(str(label)[:72])


def _utf16(text: str) -> int:
    """Telegram entity offsets are measured in UTF-16 code units."""
    return len(text.encode('utf-16-le')) // 2


def _avatar_thumbnail(label: str) -> str | None:
    """Do not invent a profile-photo URL: a syntactically plausible URL can
    return 404 or a placeholder. The public t.me page is the only source.
    """
    return None


def _trusted_public_image(raw: str) -> str | None:
    """Select only public Telegram-hosted avatars, not arbitrary OG URLs.

    The short public t.me landing page normally uses cdnN.telesco.pe/file/...
    for its tgme_page_photo_image. URLs must be public: never include a bot token.
    """
    from urllib.parse import urlsplit
    value = html.unescape(str(raw or '')).strip()
    if not value or len(value) > 4096 or any(ord(ch) < 33 for ch in value):
        return None
    if value.startswith('//'):
        value = 'https:' + value
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or '').lower()
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port:
            return None
        if re.fullmatch(r'cdn[0-9]{0,3}\.telesco\.pe', host):
            if re.fullmatch(r'/file/[a-zA-Z0-9_./~-]{20,2048}(?:\.jpe?g|\.webp|\.png)?', parsed.path):
                return value if not parsed.fragment and len(parsed.query) < 512 else None
        if host == 't.me':
            if re.fullmatch(r'/i/userpic/(?:160|320|640)/[A-Za-z0-9_-]{5,190}\.jpg', parsed.path):
                return value if not parsed.query and not parsed.fragment else None
    except (ValueError, TypeError):
        pass
    return None


def _avatar_from_public_page(html_text: str) -> str | None:
    """Parse the real profile image, preferring img.tgme_page_photo_image.

    Do not confuse Telegram's generic page icon with a user's avatar.
    """
    from html.parser import HTMLParser

    class Profile(HTMLParser):
        def __init__(self):
            super().__init__()
            self.profile_images = []
            self.meta_images = []
        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if tag.lower() == 'img' and 'tgme_page_photo_image' in values.get('class', '').split():
                self.profile_images.append(values.get('src', ''))
            if tag.lower() == 'meta':
                if values.get('property') == 'og:image' or values.get('name') == 'twitter:image':
                    self.meta_images.append(values.get('content', ''))

    parser = Profile()
    parser.feed(html_text[:160_000])
    for url in parser.profile_images + parser.meta_images:
        valid = _trusted_public_image(url)
        if valid:
            return valid
    return None


def _preview(text: str) -> str:
    """Only displayed to inline-query author, never published in the group."""
    collapsed = ' '.join(str(text).split())
    return collapsed[:88] + ('…' if len(collapsed) > 88 else '')


def _intro(row: dict) -> str:
    # The public card never contains the secret; username displayed verbatim.
    label = str(row['recipient_label'])[:72]
    heading = f'Send for {label}'
    if row['read_by'] or row['status'] == 'read':
        who = str(row['read_label'] or row['recipient_label'])[:72]
        return f'{heading}\nRead by {who}. Message removed.'
    if row['locked']:
        return f'{heading}\nPrivate whisper. Select Read to view.'
    return f'{heading}\nPrivate whisper. Unlocked for reading.'


def _card_entities(row: dict):
    """Explicit @MENTION entity, not a text link that may not notify users."""
    text = _intro(row)
    heading = text.split('\n', 1)[0]
    entities = [MessageEntity(MessageEntity.BOLD, offset=0, length=_utf16(heading))]
    for prefix, label, uid in (
        ('Send for ', str(row['recipient_label'])[:72], int(row['recipient'])),
        ('Read by ', str(row['read_label'] or row['recipient_label'])[:72], int(row['read_by'] or 0)),
    ):
        if prefix == 'Read by ' and not (row['read_by'] or row['status'] == 'read'):
            continue
        at = text.find(prefix)
        if at < 0:
            continue
        start = at + len(prefix)
        # For usernames, a real mention entity generates Telegram's @ mention.
        if USERNAME_RE.fullmatch(label):
            entities.append(MessageEntity(MessageEntity.MENTION,
                offset=_utf16(text[:start]), length=_utf16(label)))
        elif uid > 0:
            # Telegram supports deep-link text mentions for users without @names.
            entities.append(MessageEntity(MessageEntity.TEXT_LINK,
                offset=_utf16(text[:start]), length=_utf16(label),
                url=f'tg://user?id={uid}'))
    return entities


def _keyboard(row: dict, *, confirm_unlock=False):
    if row['read_by'] or row['status'] == 'read':
        return None  # Remove Read/lock controls after consumption.
    ident = row['id']
    if confirm_unlock:
        return InlineKeyboardMarkup([[ _button('Confirm unlock', style='danger', callback_data=f'bw87:c:{ident}'),
                                      _button('Keep locked', style='success', callback_data=f'bw87:k:{ident}') ]])
    lock = _button('🔒 Locked', style='success', callback_data=f'bw87:l:{ident}') if row['locked'] else _button('🔓 Unlocked', callback_data=f'bw87:l:{ident}')
    return InlineKeyboardMarkup([
        [_button('Read', style='success', callback_data=f'bw87:r:{ident}'), lock],
    ])


class Database:
    def __init__(self, folder: Path):
        self.folder = folder
        self.path = folder / 'whispers.sqlite3'
        self.lock = asyncio.Lock()
        self._last_gc = 0.0
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        # Initialization happens only once during module installation.
        db = sqlite3.connect(self.path, timeout=1.5)
        try:
            db.execute('PRAGMA busy_timeout=1500')
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('''CREATE TABLE IF NOT EXISTS whispers (
                id TEXT PRIMARY KEY,
                sender INTEGER NOT NULL,
                recipient INTEGER NOT NULL,
                recipient_label TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'writing',
                locked INTEGER NOT NULL DEFAULT 1,
                read_by INTEGER NOT NULL DEFAULT 0,
                read_label TEXT NOT NULL DEFAULT '',
                inline_id TEXT NOT NULL DEFAULT '',
                created REAL NOT NULL,
                updated REAL NOT NULL
            )''')
            db.execute('CREATE INDEX IF NOT EXISTS idx_whispers_sender ON whispers(sender,status,updated)')
            db.execute('''CREATE TABLE IF NOT EXISTS whisper_context (
                id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS whisper_candidates (
                id TEXT PRIMARY KEY, draft_id TEXT NOT NULL, sender INTEGER NOT NULL,
                body TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL
            )''')
            db.execute('CREATE INDEX IF NOT EXISTS idx_whisper_candidates_draft ON whisper_candidates(draft_id,created)')
            db.commit()
        finally:
            db.close()
        os.chmod(self.path, 0o600)

    @staticmethod
    def _dict(row):
        return dict(row) if row else None

    def _execute(self, operation):
        db = sqlite3.connect(self.path, timeout=1.5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=1500')
        try:
            return operation(db)
        finally:
            db.close()

    async def run(self, operation):
        # Never hold SQLite's busy waits on the asyncio event loop.
        async with self.lock:
            return await asyncio.to_thread(self._execute, operation)

    async def direct(self, sender: int, recipient: int, label: str, body: str):
        """Short inline whispers are independent of a group id (Telegram omits it).

        They can be displayed privately through an authenticated callback alert.
        No private text is ever returned in the inline search result.
        """
        if not body or len(body)>DIRECT_MAX_CHARS or not body.strip():
            return None
        now=time.time()
        def op(db):
            old=db.execute("SELECT id FROM whispers WHERE sender=? AND recipient=? AND body=? AND status IN ('ready','read') AND created>? ORDER BY created DESC LIMIT 1",
                           (sender,recipient,body,now-300)).fetchone()
            if old:return old['id']
            ident=secrets.token_urlsafe(16)
            db.execute("INSERT INTO whispers(id,sender,recipient,recipient_label,body,status,locked,created,updated) VALUES(?,?,?,?,?,'ready',1,?,?)",(ident,sender,recipient,label,body,now,now))
            return ident
        return await self.run(op)

    async def new(self, sender: int, recipient: int, label: str, chat_id: int = 0):
        ident = secrets.token_urlsafe(16)
        now = time.time()
        def op(db):
            db.execute('BEGIN IMMEDIATE')
            try:
                db.execute('''INSERT INTO whispers(id,sender,recipient,recipient_label,body,status,locked,created,updated)
                              VALUES(?,?,?,?,'','writing',1,?,?)''', (ident,sender,recipient,label,now,now))
                if chat_id < 0:
                    db.execute('INSERT INTO whisper_context(id,chat_id) VALUES(?,?)',(ident,int(chat_id)))
                db.execute('COMMIT')
            except BaseException:
                db.execute('ROLLBACK')
                raise
            return ident
        return await self.run(op)

    async def prepare_candidate(self, draft: dict, sender: int, body: str):
        if not body.strip() or len(body) > DIRECT_MAX_CHARS:
            return None
        now = time.time()
        ident = secrets.token_urlsafe(16)
        def op(db):
            if draft['sender'] != sender or draft['status'] != 'writing':
                return None
            fresh = db.execute("SELECT status FROM whispers WHERE id=? AND sender=?",(draft['id'],sender)).fetchone()
            if not fresh or fresh['status'] != 'writing':
                return None
            db.execute('INSERT INTO whisper_candidates(id,draft_id,sender,body,created,expires) VALUES(?,?,?,?,?,?)',
                       (ident,draft['id'],sender,body,now,now+86400))
            # Limit temporary variants produced as the user types an inline query.
            db.execute('''DELETE FROM whisper_candidates WHERE draft_id=? AND id NOT IN (
                SELECT id FROM whisper_candidates WHERE draft_id=? ORDER BY created DESC LIMIT 24)''', (draft['id'],draft['id']))
            return ident
        return await self.run(op)

    async def get(self, ident: str):
        if not ID_RE.fullmatch(ident):
            return None
        def op(db):
            now=time.time()
            sql='''SELECT w.*, COALESCE(g.chat_id,0) AS source_chat_id
                    FROM whispers w LEFT JOIN whisper_context g ON g.id=w.id WHERE w.id=?'''
            row = self._dict(db.execute(sql,(ident,)).fetchone())
            if not row:
                # Materialize only the exact variant referenced by an inline card.
                # No text is present in the public inline result or callback data.
                cand=db.execute('SELECT * FROM whisper_candidates WHERE id=? AND expires>?',(ident,now)).fetchone()
                if not cand: return None
                parent=self._dict(db.execute(sql,(cand['draft_id'],)).fetchone())
                if not parent or parent['status']!='writing' or parent['sender']!=cand['sender'] or not parent['source_chat_id']:
                    return None
                db.execute('BEGIN IMMEDIATE')
                try:
                    db.execute('''INSERT OR IGNORE INTO whispers
                        (id,sender,recipient,recipient_label,body,status,locked,created,updated)
                        VALUES(?,?,?,?,?,'ready',1,?,?)''',
                        (ident,parent['sender'],parent['recipient'],parent['recipient_label'],cand['body'],now,now))
                    db.execute('INSERT OR IGNORE INTO whisper_context(id,chat_id) VALUES(?,?)',
                               (ident,parent['source_chat_id']))
                    db.execute('COMMIT')
                except BaseException:
                    db.execute('ROLLBACK')
                    raise
                row=self._dict(db.execute(sql,(ident,)).fetchone())
            if not row: return None
            if row['status'] == 'writing' and now - row['updated'] > TTL_WRITING:
                return None
            if row['status'] in ('ready','read') and now - row['created'] > TTL_READY:
                return None
            return row
        return await self.run(op)

    async def writing(self, sender: int):
        def op(db):
            return self._dict(db.execute("SELECT * FROM whispers WHERE sender=? AND status='writing' ORDER BY updated DESC LIMIT 1",(sender,)).fetchone())
        return await self.run(op)

    async def append(self, ident: str, sender: int, text: str):
        now = time.time()
        def op(db):
            row=db.execute("SELECT body FROM whispers WHERE id=? AND sender=? AND status='writing'",(ident,sender)).fetchone()
            if row is None:
                return 'missing'
            updated = row['body'] + ('\n' if row['body'] else '') + text
            if len(updated.encode('utf-8')) > MAX_BODY:
                return 'too_long'
            db.execute("UPDATE whispers SET body=?,updated=? WHERE id=?",(updated,now,ident))
            return 'ok'
        return await self.run(op)

    async def finish(self, sender: int):
        now = time.time()
        def op(db):
            row=db.execute("SELECT * FROM whispers WHERE sender=? AND status='writing' ORDER BY updated DESC LIMIT 1",(sender,)).fetchone()
            if not row:
                return None
            if not row['body'].strip():
                return 'empty'
            db.execute("UPDATE whispers SET status='ready',updated=? WHERE id=?", (now,row['id']))
            return self._dict(db.execute('SELECT * FROM whispers WHERE id=?',(row['id'],)).fetchone())
        return await self.run(op)

    async def cancel(self, sender: int):
        def op(db):
            cur=db.execute("DELETE FROM whispers WHERE sender=? AND status='writing'",(sender,))
            return cur.rowcount
        return await self.run(op)

    async def save_inline(self, ident: str, inline: str):
        if not inline or len(inline) > 512:
            return
        def op(db):
            db.execute("UPDATE whispers SET inline_id=? WHERE id=? AND status IN ('ready','read')",(inline,ident))
        await self.run(op)

    async def set_lock(self, ident: str, sender: int, locked: bool):
        def op(db):
            cur=db.execute("UPDATE whispers SET locked=? WHERE id=? AND sender=? AND status IN ('ready','read')",(int(locked),ident,sender))
            return cur.rowcount > 0
        return await self.run(op)

    async def mark_read(self, ident: str, recipient_id: int, label: str):
        def op(db):
            # Wipe plaintext on first successful recipient view; keep only a receipt.
            cur=db.execute("UPDATE whispers SET status='read',body='',read_by=?,read_label=? WHERE id=? AND read_by=0 AND status='ready'",(recipient_id,label,ident))
            return cur.rowcount > 0
        return await self.run(op)

    async def prune(self):
        now = time.time()
        if now - self._last_gc < 86400:
            return
        self._last_gc = now
        def op(db):
            db.execute("DELETE FROM whispers WHERE (status='writing' AND updated<?) OR (status IN ('ready','read') AND created<?)", (now-TTL_WRITING, now-TTL_READY))
            db.execute('DELETE FROM whisper_context WHERE id NOT IN (SELECT id FROM whispers)')
            db.execute('DELETE FROM whisper_candidates WHERE expires<?',(now,))
        await self.run(op)


class Whisper:
    def __init__(self, app, service):
        self.app = app
        self.bot = app.bot
        self.db = Database(Path(service.config.data_dir) / DIR)
        self.known = OrderedDict()  # a lightweight in-memory username index, never persisted
        self.sendlocks = {}
        self.pending_confirmation = set()
        self.query_rates = {}
        self.avatar_cache = {}  # uid -> (monotonic expiry, bot-specific file id or None)
        self.public_avatar_cache = {}  # lowercase username -> (expiry, public image URL or None)
        self.public_avatar_tasks = {}  # never cached for longer than the lookup
        self.avatar_rate_deadline = 0.0   # getUserProfilePhotos only
        self.inline_rate_deadline = 0.0   # answerInlineQuery only
        self.callback_rate_deadline = 0.0 # answerCallbackQuery only

    @property
    def username(self):
        name = getattr(self.bot, 'username', None) or ''
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}', name):
            return 'NewBehancBot'
        return name

    def observe(self, update):
        user = getattr(update, 'effective_user', None)
        if not user or getattr(user, "is_bot", False) or not getattr(user, "username", None):
            return
        key = user.username.lower()
        self.known[key] = (int(user.id), user.username, time.monotonic())
        self.known.move_to_end(key)
        if len(self.known)>3000:
            self.known.popitem(last=False)

    async def track(self, update, context):
        self.observe(update)
        msg = getattr(update, 'effective_message', None)
        if msg and getattr(msg, 'reply_to_message', None):
            parent = getattr(msg.reply_to_message, 'from_user', None)
            if parent and parent.username:
                key = parent.username.lower()
                self.known[key] = (int(parent.id),parent.username,time.monotonic())

    def resolve(self, value: str):
        value = value.strip()
        if re.fullmatch(r'\d{5,20}', value):
            return int(value), value
        if USERNAME_RE.fullmatch(value):
            match = self.known.get(value[1:].lower())
            if match and time.monotonic()-match[2] < 24*3600:
                return match[0], '@'+match[1]
        return None

    async def resolve_async(self, value: str, group: int | None = None):
        """Resolve only observed Telegram username/ID from GC/XP source DB.

        Telegram Bot API cannot resolve an arbitrary private @username by itself.
        Missing/ambiguous handles fail closed, never associate text with a guess.
        """
        resolved=self.resolve(value)
        if resolved: return resolved
        if not USERNAME_RE.fullmatch(value):return None
        query=value[1:].lower()
        root=Path(self.db.folder).parent
        candidates=[]
        for name, table in (('gc/messages.sqlite3','gc_users'),('xp/experience.sqlite3','xp_users')):
            path=root/name
            if not path.is_file() or path.is_symlink():continue
            def read(path=path,table=table):
                c=sqlite3.connect(f'file:{path}?mode=ro',uri=True,timeout=.4)
                c.row_factory=sqlite3.Row
                try:
                    c.execute('PRAGMA busy_timeout=300')
                    if group and int(group)<0:
                        rows=c.execute(f'SELECT user_id,chat_id,username FROM {table} WHERE chat_id=? AND username=? COLLATE NOCASE LIMIT 4',(group,query)).fetchall()
                    else:
                        rows=c.execute(f'SELECT user_id,chat_id,username FROM {table} WHERE username=? COLLATE NOCASE LIMIT 16',(query,)).fetchall()
                    return [(int(r['user_id']),int(r['chat_id'])) for r in rows]
                except sqlite3.Error:return []
                finally:c.close()
            candidates.extend(await asyncio.to_thread(read))
        unique={uid for uid,chat in candidates if uid>0 and chat<0}
        if len(unique)==1:return unique.pop(), value
        return None

    async def avatar_file_id(self, uid: int):
        # Only current bot's photo ID is usable; never expose getFile URL/token.
        now=time.monotonic()
        cached=self.avatar_cache.get(uid)
        if cached and cached[0]>now:return cached[1]
        if len(self.avatar_cache)>1000:
            self.avatar_cache={k:v for k,v in self.avatar_cache.items() if v[0]>now}
        if now < self.avatar_rate_deadline:return None
        fid=None
        try:
            photos=await asyncio.wait_for(self.bot.get_user_profile_photos(int(uid),limit=1),timeout=5)
            if getattr(photos,'photos',None) and photos.photos[0]:
                fid=photos.photos[0][-1].file_id
        except RetryAfter as exc:
            value=getattr(exc,'retry_after',1)
            seconds=value.total_seconds() if hasattr(value,'total_seconds') else float(value)
            self.avatar_rate_deadline=max(self.avatar_rate_deadline,now+max(1,seconds))
        except (BadRequest,Forbidden,asyncio.TimeoutError):pass
        except Exception as exc:LOG.debug('avatar unavailable (%s)',type(exc).__name__)
        self.avatar_cache[uid]=(now+(1800 if fid else 180),fid)
        return fid

    async def _fetch_public_avatar(self, name: str):
        """Request only the public Telegram profile page, with a strict timeout.

        This makes no Bot API request and never puts a bot token in a URL.
        No photo is exposed when the public profile does not expose one.
        """
        import httpx  # Already installed as python-telegram-bot dependency.
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(1.8),
                                         follow_redirects=False) as client:
                response = await client.get(f'https://t.me/{name}',
                                            headers={'Accept':'text/html'},
                                            follow_redirects=False)
            if response.status_code != 200 or len(response.content) > 160_000:
                return None
            if 'text/html' not in response.headers.get('content-type', ''):
                return None
            return _avatar_from_public_page(response.text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.debug('public avatar page unavailable (%s)', type(exc).__name__)
            return None

    async def thumbnail(self, label: str):
        """Use actual public avatar only. Never substitute a blind 404 URL.

        Inflight requests are shared between keystrokes. Failures are cached
        briefly; successful CDN URLs are cached for 10 minutes. This code never
        calls Telegram Bot API photo methods or modifies other inline results.
        """
        if not USERNAME_RE.fullmatch(label):
            return None
        username = label[1:].lower()
        now = time.monotonic()
        cache = self.public_avatar_cache.get(username)
        if cache and cache[0] > now:
            return cache[1]
        task = self.public_avatar_tasks.get(username)
        if task is None:
            if len(self.public_avatar_cache) > 512:
                self.public_avatar_cache = {k:v for k,v in self.public_avatar_cache.items() if v[0] > now}
            task = asyncio.create_task(self._fetch_public_avatar(username), name='bw94_public_avatar')
            self.public_avatar_tasks[username] = task
            def finished(done):
                if self.public_avatar_tasks.get(username) is done:
                    self.public_avatar_tasks.pop(username, None)
                try:
                    url = done.result()
                except (Exception, asyncio.CancelledError):
                    url = None
                self.public_avatar_cache[username] = (time.monotonic() + (600 if url else 45), url)
            task.add_done_callback(finished)
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=1.55)
        except asyncio.TimeoutError:
            # Keep the inline message sendable even if public Telegram is slow.
            return None
    async def create(self, update, context):
        """Open the in-group inline composer; never receive the secret publicly."""
        user = update.effective_user
        msg = update.effective_message
        chat = update.effective_chat
        if not user or not msg or not chat:
            return
        self.observe(update)
        if chat.type not in ('group', 'supergroup'):
            await msg.reply_text('Use /ws in a group or @'+self.username+' @recipient message in inline mode.', do_quote=False)
            raise ApplicationHandlerStop
        args = list(getattr(context, 'args', []) or [])
        # Anything after the target in a public /ws command would be leaked.
        if len(args) > 1:
            await msg.reply_text('Do not write a whisper in a public command. Use inline mode: @'+self.username+' @recipient message.', do_quote=False)
            raise ApplicationHandlerStop
        replying = getattr(msg, 'reply_to_message', None)
        target_user = getattr(replying, 'from_user', None) if replying else None
        if target_user and not getattr(target_user, 'is_bot', False) and target_user.id != user.id:
            recipient_id = int(target_user.id)
            recipient_label = '@' + target_user.username if target_user.username else target_user.full_name
            inline_target = '@' + target_user.username + ' ' if target_user.username else None
            if target_user.username:
                self.known[target_user.username.lower()] = (recipient_id, target_user.username, time.monotonic())
        else:
            resolved = await self.resolve_async(args[0], group=int(chat.id)) if args else None
            if not resolved or resolved[0] == user.id:
                await msg.reply_text('Reply to a member with /ws, or use /ws @username. You can also use @'+self.username+' @username message directly.', do_quote=False)
                raise ApplicationHandlerStop
            recipient_id, recipient_label = resolved
            inline_target = recipient_label + ' ' if recipient_label.startswith('@') and USERNAME_RE.fullmatch(recipient_label) else None
            if inline_target:
                self.known[recipient_label[1:].lower()] = (recipient_id, recipient_label[1:], time.monotonic())
        await self.db.prune()
        # For users without usernames, keep a recipient-bound opaque draft.
        # The inline query never contains the secret before the sender types it.
        query_prefix = inline_target
        if not query_prefix:
            ident = await self.db.new(int(user.id), recipient_id, recipient_label, chat_id=int(chat.id))
            query_prefix = f'ws {ident} '
        kb = InlineKeyboardMarkup([[
            _button('Send for ' + recipient_label, style='success', switch_inline_query_current_chat=query_prefix)
        ]])
        await msg.reply_text('Send for ' + recipient_label + '. Write the whisper in the inline field and select the result. Maximum 200 characters.', reply_markup=kb, do_quote=False)
        raise ApplicationHandlerStop

    async def inline(self, update, context):
        q = update.inline_query
        if not q:
            return
        try:
            # The inline actor can address themselves, too. Previously the
            # explicit self-recipient check returned an empty result.
            self.observe(update)
            if getattr(q, 'chat_type', None) not in (None, 'group', 'supergroup'):
                await q.answer([], cache_time=0, is_personal=True)
                raise ApplicationHandlerStop
            raw = (q.query or '').strip()
            if not raw:
                await q.answer([], cache_time=0, is_personal=True)
                raise ApplicationHandlerStop
            if time.monotonic() < self.inline_rate_deadline:
                # Do not issue repeated answerInlineQuery during its actual cooldown.
                raise ApplicationHandlerStop
            row = None
            preview_body = ''
            parts = raw.split(' ', 2)
            if parts[0].lower() == 'ws' and len(parts) > 1 and ID_RE.fullmatch(parts[1]):
                # Draft-bound to a reply target, for users without username.
                draft = await self.db.get(parts[1])
                if not draft or draft['sender'] != q.from_user.id or not draft.get('source_chat_id'):
                    await q.answer([], cache_time=0, is_personal=True)
                    raise ApplicationHandlerStop
                if len(parts) != 3 or not parts[2].strip() or len(parts[2].strip()) > DIRECT_MAX_CHARS:
                    await q.answer([], cache_time=0, is_personal=True)
                    raise ApplicationHandlerStop
                if draft['status'] != 'writing':
                    await q.answer([], cache_time=0, is_personal=True)
                    raise ApplicationHandlerStop
                preview_body = parts[2].strip()
                candidate = await self.db.prepare_candidate(draft, q.from_user.id, preview_body)
                if not candidate:
                    await q.answer([], cache_time=0, is_personal=True)
                    raise ApplicationHandlerStop
                row = dict(draft)
                row.update(id=candidate, status='ready', body='')
            else:
                # Both @Bot @username text and @Bot ws @username text are supported.
                if parts[0].lower() == 'ws':
                    if len(parts) != 3:
                        await q.answer([], cache_time=0, is_personal=True)
                        raise ApplicationHandlerStop
                    target_name, body = parts[1], parts[2].strip()
                elif raw.startswith('@') and ' ' in raw:
                    target_name, body = raw.split(' ', 1)
                    body = body.strip()
                else:
                    return  # Leave unrelated inline searches for other modules.
                if (not USERNAME_RE.fullmatch(target_name) or not body or
                    len(body) > DIRECT_MAX_CHARS):
                    await q.answer([], cache_time=0, is_personal=True)
                    raise ApplicationHandlerStop
                preview_body = body
                # Testing your own whisper is valid. This ID is obtained from
                # the authenticated Telegram inline sender, not guessed.
                own_handle = getattr(q.from_user, 'username', None)
                if own_handle and target_name.lower() == ('@' + own_handle).lower():
                    target = (int(q.from_user.id), '@' + own_handle)
                else:
                    target = await self.resolve_async(target_name)
                if not target:
                    await q.answer([], cache_time=0, is_personal=True)
                    raise ApplicationHandlerStop
                ident = await self.db.direct(int(q.from_user.id), int(target[0]), target[1], body)
                row = await self.db.get(ident) if ident else None
            if not row:
                await q.answer([], cache_time=0, is_personal=True)
                raise ApplicationHandlerStop
            # A text ARTICLE is essential: cached PHOTO results appear as a
            # large media tile in Telegram and hide the Send for/description
            # row on clients such as Cherrygram, even with message overrides.
            # The thumbnail is purely visual and is NEVER sent to the group.
            text = _intro(row)
            markup = _keyboard(row)
            title = 'Send for ' + row['recipient_label']
            description = _preview(preview_body) or 'Private whisper'
            message = InputTextMessageContent(
                text, entities=_card_entities(row), disable_web_page_preview=True,
            )
            thumb = await self.thumbnail(row['recipient_label'])
            result_kwargs = dict(
                id='bw87_' + row['id'],
                title=title,
                description=description,
                input_message_content=message,
                reply_markup=markup,
            )
            if thumb:
                result_kwargs.update(thumbnail_url=thumb,
                                     thumbnail_width=80, thumbnail_height=80)
            # No InlineQueryResultPhoto/CachedPhoto is instantiated anywhere.
            result = InlineQueryResultArticle(**result_kwargs)
            try:
                await q.answer([result], cache_time=0, is_personal=True)
            except BadRequest:
                if not thumb:
                    raise
                # Some Telegram deployments reject missing/hidden avatar URLs.
                # In that case keep the SEND operation, only drop the thumbnail.
                result_kwargs.pop('thumbnail_url')
                result_kwargs.pop('thumbnail_width')
                result_kwargs.pop('thumbnail_height')
                await q.answer([InlineQueryResultArticle(**result_kwargs)],
                               cache_time=0, is_personal=True)
        except ApplicationHandlerStop:
            raise
        except RetryAfter as exc:
            value = getattr(exc, 'retry_after', 1)
            seconds = value.total_seconds() if hasattr(value, 'total_seconds') else float(value)
            self.inline_rate_deadline = max(self.inline_rate_deadline, time.monotonic()+max(1, seconds))
            LOG.warning('whisper inline Telegram rate limited; no retry; seconds=%.0f', seconds)
        except Exception as exc:
            LOG.warning('whisper inline failed (%s)', type(exc).__name__)
        raise ApplicationHandlerStop

    async def chosen(self, update, context):
        chosen=getattr(update,'chosen_inline_result',None)
        if not chosen or not chosen.result_id.startswith('bw87_'):
            return
        ident=chosen.result_id[5:]
        row=await self.db.get(ident)
        if row and row['sender']==chosen.from_user.id:
            await self.db.save_inline(ident,getattr(chosen,'inline_message_id',None))
        raise ApplicationHandlerStop

    async def _edit_card(self, row, callback=None):
        text=_intro(row)
        markup=_keyboard(row)
        if callback:
            try:
                await callback.edit_message_text(text,entities=_card_entities(row),reply_markup=markup,disable_web_page_preview=True)
            except BadRequest:
                # Cached-photo inline cards are photo messages. For these,
                # Telegram permits editMessageCaption but not editMessageText.
                await callback.edit_message_caption(caption=text,caption_entities=_card_entities(row),reply_markup=markup)
        elif row.get('inline_id'):
            try:
                await self.bot.edit_message_text(inline_message_id=row['inline_id'],text=text,entities=_card_entities(row),reply_markup=markup,disable_web_page_preview=True)
            except BadRequest:
                await self.bot.edit_message_caption(inline_message_id=row['inline_id'],caption=text,caption_entities=_card_entities(row),reply_markup=markup)

    async def _mark_group(self, row, callback=None):
        latest=await self.db.get(row['id'])
        if not latest:
            return
        try:
            await self._edit_card(latest,callback)
        except (RetryAfter, BadRequest, Forbidden) as exc:
            LOG.info('receipt group edit deferred (%s)',type(exc).__name__)

    async def deliver_by_token(self, ident, user, msg=None, callback=None):
        """Only callback.alert is permitted to show the secret; no private DM."""
        if callback is None:
            return
        row = await self.db.get(ident)
        if row and row['status'] == 'read':
            await callback.answer('Whisper already read and removed.', show_alert=True)
            return
        if not row or row['status'] != 'ready':
            await callback.answer('Whisper expired.', show_alert=True)
            return
        if row['locked'] and user.id not in (row['recipient'], row['sender']):
            await callback.answer('Only the recipient can read this whisper.', show_alert=True)
            return
        if len(row['body']) > DIRECT_MAX_CHARS:
            await callback.answer('Legacy whisper too long for private alert. Please resend with 200 characters or less.', show_alert=True)
            return
        lock = self.sendlocks.setdefault(ident, asyncio.Lock())
        async with lock:
            row = await self.db.get(ident)
            if row and row['status'] == 'read':
                await callback.answer('Whisper already read and removed.', show_alert=True)
                return
            if not row or row['status'] != 'ready':
                await callback.answer('Whisper expired.', show_alert=True)
                return
            if row['locked'] and user.id not in (row['recipient'], row['sender']):
                await callback.answer('Only the recipient can read this whisper.', show_alert=True)
                return
            try:
                await callback.answer(row['body'], show_alert=True, cache_time=0)
            except RetryAfter as exc:
                value = getattr(exc, 'retry_after', 1)
                seconds = value.total_seconds() if hasattr(value, 'total_seconds') else float(value)
                self.callback_rate_deadline = max(self.callback_rate_deadline, time.monotonic()+max(1, seconds))
                LOG.warning('whisper read rate limited; no retry')
                return
            except (BadRequest, Forbidden) as exc:
                LOG.warning('whisper private read unavailable (%s)', type(exc).__name__)
                return
            if user.id == row['recipient']:
                fresh = await self.db.mark_read(ident, user.id, '@'+user.username if user.username else user.full_name)
                if fresh:
                    await self._mark_group(row, callback)

    async def button(self, update, context):
        q=update.callback_query
        if not q or not q.data or not q.data.startswith('bw87:'):
            return
        m=re.fullmatch(r'bw87:([rlck]):([A-Za-z0-9_-]{20,30})',q.data)
        if not m:
            await q.answer('Invalid whisper.',show_alert=False)
            raise ApplicationHandlerStop
        action,ident=m.groups()
        row=await self.db.get(ident)
        if not row:
            await q.answer('Whisper expired.',show_alert=False)
            raise ApplicationHandlerStop
        if getattr(q,'inline_message_id',None):
            await self.db.save_inline(ident,q.inline_message_id)
        user=q.from_user
        if action=='r':
            await self.deliver_by_token(ident,user,callback=q)
            raise ApplicationHandlerStop
        if user.id!=row['sender']:
            await q.answer('Only the sender can change the lock.',show_alert=False)
            raise ApplicationHandlerStop
        if action=='l':
            if row['locked']:
                self.pending_confirmation.add((ident,user.id))
                await q.answer('Confirm only if others may read this whisper.',show_alert=False)
                try:
                    await q.edit_message_reply_markup(reply_markup=_keyboard(row,confirm_unlock=True))
                except (BadRequest,RetryAfter):
                    self.pending_confirmation.discard((ident,user.id))
            else:
                await self.db.set_lock(ident,user.id,True)
                revised=await self.db.get(ident)
                await q.answer('Locked.',show_alert=False)
                try:
                    await self._edit_card(revised,q)
                except (BadRequest,RetryAfter):
                    pass
        elif action=='k':
            self.pending_confirmation.discard((ident,user.id))
            await q.answer('Kept private.',show_alert=False)
            try: await q.edit_message_reply_markup(reply_markup=_keyboard(row))
            except (BadRequest,RetryAfter): pass
        elif action=='c':
            if (ident,user.id) not in self.pending_confirmation:
                await q.answer('Unlock was not requested.',show_alert=False)
                raise ApplicationHandlerStop
            self.pending_confirmation.discard((ident,user.id))
            await self.db.set_lock(ident,user.id,False)
            revised=await self.db.get(ident)
            await q.answer('Unlocked. Others can now read privately.',show_alert=False)
            try: await self._edit_card(revised,q)
            except (BadRequest,RetryAfter): pass
        raise ApplicationHandlerStop



def _safe(callback):
    async def guarded(update, context):
        keep = preserve_content.set(True)
        try:
            return await callback(update, context)
        except ApplicationHandlerStop:
            raise
        except RetryAfter:
            # A real Telegram flood-control response is never retried here.
            LOG.warning('whisper request rate-limited; not retried')
            raise ApplicationHandlerStop
        except (BadRequest, Forbidden) as exc:
            LOG.warning('whisper request unavailable (%s)',type(exc).__name__)
            raise ApplicationHandlerStop
        except Exception as exc:
            # Avoid revealing draft contents, token or recipient identifiers in logs.
            LOG.error('whisper handler error (%s)',type(exc).__name__)
            raise ApplicationHandlerStop
        finally:
            preserve_content.reset(keep)
    return guarded


def install(app, service):
    existing=getattr(service,'behanc_whisper87',None)
    if existing: return existing
    module=Whisper(app,service)
    # Use isolated handler groups, after BEHANC group guard (-1000000).
    app.add_handler(CommandHandler('ws',_safe(module.create)),group=-980000)
    app.add_handler(InlineQueryHandler(_safe(module.inline),pattern=r'^(?:ws(?:\s|$)|@[A-Za-z][A-Za-z0-9_]{4,31}\s)'),group=-980000)
    app.add_handler(ChosenInlineResultHandler(_safe(module.chosen)),group=-980000)
    app.add_handler(CallbackQueryHandler(_safe(module.button),pattern=r'^bw87:'),group=-980000)
    app.add_handler(MessageHandler(filters.TEXT,_safe(module.track)),group=-960000)
    service.behanc_whisper87=module
    # Passive, read-only core heartbeat; no automatic restarts and no Telegram sends.
    try:
        from .health89 import install as _install_health89
        _install_health89(app, service)
    except Exception as exc:
        LOG.error('BEHANC CORE89 | health instrumentation unavailable (%s)',type(exc).__name__)
    LOG.info('BEHANC WHISPER94 | ready | true public CDN avatar only + unchanged private Read/OK')
    return module
