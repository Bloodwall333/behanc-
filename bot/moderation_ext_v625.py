"""MediaGuard 6.25.3: native Telegram moderation with explicit privilege boundaries.

Commands: /k, /m, /adm, /g, /ung, /mod, /z.
All persistent settings are stored separately, never inside the main XP DB.
Bot-managed delegation is separate from native Telegram administrator rights.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import html
import logging
import re
import sqlite3
import time
import unicodedata
from pathlib import Path
from typing import Optional

from telegram import (
    BotCommand, BotCommandScopeAllChatAdministrators, BotCommandScopeChat,
    ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup,
)
from telegram.constants import ChatMemberStatus
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
    MessageHandler, filters,
)

LOG = logging.getLogger('media_guard.mod')
CALLBACK = 'mgmod:'
RE_USERNAME = re.compile(r'^@[A-Za-z0-9_]{5,32}$')
RE_URL = re.compile(r'(?i)(?<!\w)(?:https?://|www\.|t\.me/|telegram\.me/|discord\.gg/|wa\.me/|bit\.ly/|tinyurl\.com/)[^\s<>()]+|(?i:(?<![\w@])(?:[a-z0-9-]+\.)+(?:com|net|org|br|io|gg|co|app|dev|me|xyz|info|ru|tv|shop|site)\b(?:/[^\s<>()]*)?)')
RE_DURATION = re.compile(r'^(\d{1,4})([mhd])$')
ADMIN_FLAGS = (
    'can_manage_chat', 'can_change_info', 'can_post_messages',
    'can_edit_messages', 'can_delete_messages', 'can_invite_users',
    'can_restrict_members', 'can_pin_messages', 'can_promote_members',
    'can_manage_video_chats', 'can_manage_topics',
    'can_post_stories', 'can_edit_stories', 'can_delete_stories',
    'can_manage_direct_messages', 'can_manage_tags',
)
# Existing legacy native privileges are retained only to read older /adm records.
PERMISSION_NAMES = {
    'mute': 'can_restrict_members',
    'ban': 'can_restrict_members',
    'restrict': 'can_restrict_members',
    'delete': 'can_delete_messages',
    'pin': 'can_pin_messages',
    'invite': 'can_invite_users',
    'info': 'can_change_info',
    'topics': 'can_manage_topics',
    'call': 'can_manage_video_chats',
}
# A delegated right authorizes only MediaGuard actions, never Telegram administration.
DELEGATED_ACTIONS = ('mute', 'ban', 'delete')


def button(text: str, *, success: bool = False, callback_data=None, url=None):
    params = {'text': text, 'style': 'success' if success else 'primary'}
    if callback_data is not None:
        params['callback_data'] = callback_data
    elif url is not None:
        params['url'] = url
    else:
        raise ValueError('button missing action')
    try:
        return InlineKeyboardButton(**params)
    except TypeError:  # older PTB: color is only presentation
        params.pop('style', None)
        return InlineKeyboardButton(**params)


def markup(*buttons):
    return InlineKeyboardMarkup([[b] for b in buttons])


def mention(user_id: int, name: str) -> str:
    return '<a href="tg://user?id={}">{}</a>'.format(
        int(user_id), html.escape(name or str(user_id))[:120])


def title_safe(raw: str) -> str:
    title = raw.strip()
    if not (1 <= len(title) <= 16):
        raise ValueError('Admin title must be between 1 and 16 characters.')
    if any(unicodedata.category(c) in {'So', 'Cs', 'Cc', 'Cf'} or c in '\ufe0f\ufe0e' for c in title):
        raise ValueError('Admin title must not contain emojis or control characters.')
    return title


def duration(raw: str, default_minutes: int) -> int:
    if not raw:
        return int(default_minutes)
    match = RE_DURATION.fullmatch(raw.lower())
    if not match:
        raise ValueError('Use a duration such as 10m, 2h or 1d.')
    minutes = int(match.group(1)) * {'m': 1, 'h': 60, 'd': 1440}[match.group(2)]
    if not 1 <= minutes <= 525600:
        raise ValueError('Duration must be between 1 minute and 365 days.')
    return minutes


def mute_permissions():
    return ChatPermissions(
        can_send_messages=False, can_send_audios=False,
        can_send_documents=False, can_send_photos=False,
        can_send_videos=False, can_send_video_notes=False,
        can_send_voice_notes=False, can_send_polls=False,
        can_send_other_messages=False, can_add_web_page_previews=False,
        can_change_info=False, can_invite_users=False,
        can_pin_messages=False, can_manage_topics=False,
        can_edit_tag=False, can_react_to_messages=False,
    )


def restore_permissions(chat):
    # Telegram's default chat permissions may be more restrictive than an
    # open group. Never unmute by giving privileges above the group defaults.
    allowed = getattr(chat, 'permissions', None)
    if allowed is not None:
        return allowed
    return ChatPermissions(
        can_send_messages=True, can_send_audios=True,
        can_send_documents=True, can_send_photos=True,
        can_send_videos=True, can_send_video_notes=True,
        can_send_voice_notes=True, can_send_polls=True,
        can_send_other_messages=True, can_add_web_page_previews=True,
        can_invite_users=False, can_change_info=False,
        can_pin_messages=False, can_manage_topics=False,
    )


def admin_rights(member=None):
    data = {k: bool(getattr(member, k, False)) for k in ADMIN_FLAGS}
    data['can_manage_chat'] = True  # unavoidable admin log privilege
    return data


def limited_promote(rights):
    # Never pass channel-specific rights for a supergroup.
    usable = (
        'can_manage_chat', 'can_change_info', 'can_delete_messages',
        'can_invite_users', 'can_restrict_members', 'can_pin_messages',
        'can_promote_members', 'can_manage_video_chats', 'can_manage_topics',
        'can_post_stories', 'can_edit_stories', 'can_delete_stories',
        'can_manage_tags',
    )
    return {k: bool(rights.get(k, False)) for k in usable}


def find_link(message) -> bool:
    text = (getattr(message, 'text', None) or getattr(message, 'caption', None) or '')
    if RE_URL.search(text):
        return True
    for ent in tuple(getattr(message, 'entities', None) or ()) + tuple(getattr(message, 'caption_entities', None) or ()):
        if str(getattr(ent, 'type', '')).lower() in ('url', 'text_link'):
            return True
    return False


def forwarded_from_forbidden(message) -> bool:
    origin = getattr(message, 'forward_origin', None)
    if origin is None:
        source = getattr(message, 'forward_from_chat', None)
        user = getattr(message, 'forward_from', None)
        return bool(source or (user and getattr(user, 'is_bot', False)))
    kind = str(getattr(origin, 'type', '')).lower()
    if kind in ('channel', 'chat'):
        return True
    sender = getattr(origin, 'sender_user', None)
    return bool(sender and getattr(sender, 'is_bot', False))


class ModerationExtension:
    def __init__(self, service):
        self.s = service
        root = Path(service.config.data_dir)
        self.dbpath = root / 'mod_v625.sqlite3'
        self._lock = asyncio.Lock()
        self._notice_last = {}
        self._error_recent = {}  # keyed by user and error; chat notices are rate-limited
        self._seen_recent = {}
        self._rule_cache = {}
        self._profile = None
        self._init_db()

    def _connect(self):
        con = sqlite3.connect(str(self.dbpath), timeout=5)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA busy_timeout=5000')
        return con

    def _init_db(self):
        self.dbpath.parent.mkdir(parents=True, exist_ok=True)
        if self.dbpath.is_symlink():
            raise RuntimeError('Unsafe moderation database symlink')
        con = self._connect()
        try:
            con.execute('PRAGMA journal_mode=WAL')
            con.executescript('''
                CREATE TABLE IF NOT EXISTS rules (
                    chat_id INTEGER PRIMARY KEY,
                    link_action TEXT NOT NULL DEFAULT 'delete',
                    forward_action TEXT NOT NULL DEFAULT 'mute',
                    mute_minutes INTEGER NOT NULL DEFAULT 60
                );
                CREATE TABLE IF NOT EXISTS known (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    name TEXT NOT NULL,
                    last_seen INTEGER NOT NULL,
                    PRIMARY KEY(chat_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS known_username
                    ON known(chat_id, username COLLATE NOCASE);
                CREATE TABLE IF NOT EXISTS managed (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    is_tag_admin INTEGER NOT NULL DEFAULT 0,
                    flags TEXT NOT NULL DEFAULT '',
                    tag_title TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(chat_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS delegated_rights (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('mute','ban','delete')),
                    granted_by INTEGER NOT NULL,
                    granted_at INTEGER NOT NULL,
                    PRIMARY KEY(chat_id,user_id,action)
                );
                CREATE INDEX IF NOT EXISTS delegated_by_user
                    ON delegated_rights(chat_id,user_id);
            ''')
            con.commit()
        finally:
            con.close()

    def _row(self, sql, args=()):
        with closing(self._connect()) as con:
            return con.execute(sql, args).fetchone()

    def _run(self, sql, args=()):
        with closing(self._connect()) as con:
            con.execute(sql, args)
            con.commit()

    def save_user(self, chat_id, user):
        if not user or getattr(user, 'is_bot', False):
            return
        self._run('''INSERT INTO known(chat_id,user_id,username,name,last_seen)
          VALUES(?,?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET
          username=excluded.username, name=excluded.name, last_seen=excluded.last_seen''',
          (chat_id, int(user.id), getattr(user, 'username', None),
           str(getattr(user, 'full_name', None) or user.id)[:128], int(time.time())))

    def config(self, chat_id):
        cached=self._rule_cache.get(chat_id)
        now=time.monotonic()
        if cached and now-cached[0]<30:
            return dict(cached[1])
        row = self._row('SELECT * FROM rules WHERE chat_id=?', (chat_id,))
        config = dict(row) if row else {'chat_id': chat_id, 'link_action': 'delete',
                                      'forward_action': 'mute', 'mute_minutes': 60}
        if len(self._rule_cache)>4096:
            self._rule_cache.clear()
        self._rule_cache[chat_id]=(now,config)
        return dict(config)

    def set_rule(self, chat_id, key, value):
        if key == 'mute_minutes':
            if not isinstance(value, int) or not 1 <= value <= 525600:
                raise ValueError('Invalid duration.')
        elif key in ('link_action', 'forward_action'):
            if value not in ('off', 'delete', 'mute'):
                raise ValueError('Invalid moderation rule.')
        else:
            raise ValueError('Invalid rule name.')
        self._run('INSERT INTO rules(chat_id) VALUES(?) ON CONFLICT(chat_id) DO NOTHING', (chat_id,))
        self._run(f'UPDATE rules SET {key}=? WHERE chat_id=?', (value, chat_id))
        self._rule_cache.pop(chat_id,None)

    def has_delegation(self, chat_id: int, user_id: int, action: str) -> bool:
        if action not in DELEGATED_ACTIONS:
            return False
        return self._row('''SELECT 1 FROM delegated_rights
            WHERE chat_id=? AND user_id=? AND action=?''',
            (int(chat_id), int(user_id), action)) is not None

    def set_delegation(self, chat_id: int, user_id: int, action: str, granted_by: int):
        if action not in DELEGATED_ACTIONS:
            raise ValueError('Unsupported delegation.')
        self._run('''INSERT INTO delegated_rights(chat_id,user_id,action,granted_by,granted_at)
            VALUES(?,?,?,?,?) ON CONFLICT(chat_id,user_id,action) DO UPDATE SET
            granted_by=excluded.granted_by,granted_at=excluded.granted_at''',
            (int(chat_id), int(user_id), action, int(granted_by), int(time.time())))

    def remove_delegation(self, chat_id: int, user_id: int, action: str | None = None):
        if action is not None and action not in DELEGATED_ACTIONS:
            raise ValueError('Unsupported delegation.')
        if action is None:
            self._run('DELETE FROM delegated_rights WHERE chat_id=? AND user_id=?',
                      (int(chat_id), int(user_id)))
        else:
            self._run('DELETE FROM delegated_rights WHERE chat_id=? AND user_id=? AND action=?',
                      (int(chat_id), int(user_id), action))

    def delegated_actions(self, chat_id: int, user_id: int) -> tuple[str,...]:
        with closing(self._connect()) as con:
            rows = con.execute('''SELECT action FROM delegated_rights
                WHERE chat_id=? AND user_id=? ORDER BY action''',
                (int(chat_id), int(user_id))).fetchall()
        return tuple(row['action'] for row in rows)

    @staticmethod
    def _group(update):
        chat = update.effective_chat
        if not chat or chat.type not in ('group', 'supergroup'):
            raise ValueError('Use this command inside a group.')
        if not update.effective_user:
            raise PermissionError('An identifiable administrator is required.')
        return chat

    async def _operator(self, update, *, owner_only=False, action: str | None = None):
        chat = self._group(update)
        actor = await self.s.bot.get_chat_member(chat.id, update.effective_user.id)
        native_admin = actor.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)
        if owner_only:
            from .handlers import OWNER_ID
            if not native_admin or (actor.status != ChatMemberStatus.OWNER
                    and update.effective_user.id != OWNER_ID):
                raise PermissionError('Only the group owner can delegate permissions.')
        elif not native_admin:
            if action not in DELEGATED_ACTIONS or not await asyncio.to_thread(
                    self.has_delegation, chat.id, update.effective_user.id, action):
                raise PermissionError('This action requires group administrator permission.')
        me = await self.s.bot.get_chat_member(chat.id, self.s.bot.id)
        if me.status not in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
            raise PermissionError('The bot must be a group administrator.')
        return chat, me

    async def _target(self, update, args):
        chat = update.effective_chat
        reply = getattr(update.effective_message, 'reply_to_message', None)
        target = getattr(reply, 'from_user', None) if reply else None
        if target:
            self.save_user(chat.id, target)
            return target.id, target.username or target.full_name, list(args)
        if not args:
            raise ValueError('Reply to a user or provide @username.')
        name, rest = args[0], list(args[1:])
        if name.isdecimal() and 1 <= int(name) <= 2**63 - 1:
            user_id = int(name)
            row = self._row('SELECT * FROM known WHERE chat_id=? AND user_id=?', (chat.id, user_id))
            return user_id, (row['username'] or row['name']) if row else str(user_id), rest
        if not RE_USERNAME.fullmatch(name):
            raise ValueError('Use @username, numeric user ID, or reply to a message.')
        username = name[1:]
        row = self._row('''SELECT * FROM known WHERE chat_id=? AND username=? COLLATE NOCASE
            ORDER BY last_seen DESC LIMIT 1''', (chat.id, username))
        if not row:
            # Use XP's already known member registry when available.
            xp = getattr(self.s, 'xp', None)
            database = getattr(xp, 'db', None)
            db = getattr(database, 'db', None)
            if db is not None:
                try:
                    async with db.execute('''SELECT user_id,name FROM xp_users
                        WHERE chat_id=? AND username=? COLLATE NOCASE LIMIT 1''',
                        (chat.id, username)) as cursor:
                        xp_row = await cursor.fetchone()
                    if xp_row:
                        return int(xp_row[0]), username, rest
                except (sqlite3.Error, AttributeError, TypeError):
                    pass
            raise ValueError('Username not registered. Reply to a message from that user first.')
        return int(row['user_id']), row['username'] or row['name'], rest

    async def _safe_target(self, chat_id, user_id):
        from .handlers import OWNER_ID
        if user_id in (self.s.bot.id, OWNER_ID):
            raise PermissionError('This account cannot be moderated.')
        member = await self.s.bot.get_chat_member(chat_id, user_id)
        if member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
            raise PermissionError('Administrators cannot be moderated by this command.')
        return member

    @staticmethod
    async def _say(update, text, **kwargs):
        message = update.effective_message
        if message is None:
            return None
        return await message.get_bot().send_message(
            chat_id=message.chat_id,
            message_thread_id=getattr(message, 'message_thread_id', None),
            text=text, parse_mode='HTML', **kwargs)

    async def _error(self, update, exc):
        reason = str(exc)
        # Prevent cascades of identical error messages (e.g. unauthorized
        # moderation commands replayed after reconnect). Never block commands.
        actor = getattr(update, 'effective_user', None)
        chat = getattr(update, 'effective_chat', None)
        key = (getattr(chat, 'id', None), getattr(actor, 'id', None),
               type(exc).__name__, reason[:160])
        now = time.monotonic()
        if now - self._error_recent.get(key, -1e9) < 45:
            LOG.info('Suppressed duplicate moderation error response')
            return
        if len(self._error_recent) > 2048:
            self._error_recent.clear()
        self._error_recent[key] = now
        if isinstance(exc, (BadRequest, Forbidden)):
            reason = 'The bot lacks the required group permissions or cannot modify this member.'
        elif not isinstance(exc, (ValueError, PermissionError)):
            LOG.exception('Moderation operation failed', exc_info=exc)
            reason = 'The operation could not be completed. Check bot permissions.'
        try:
            await self._say(update, html.escape(reason[:350]))
        except TelegramError:
            LOG.warning('Moderation error notice failed', exc_info=True)

    async def _execute(self, update, op):
        try:
            # Outdated Telegram commands must not trigger replies/actions
            # after an outage or during a congested reconnect.
            message = getattr(update, 'effective_message', None)
            sent_at = getattr(message, 'date', None)
            if isinstance(sent_at, datetime):
                if sent_at.tzinfo is None:
                    sent_at = sent_at.replace(tzinfo=timezone.utc)
                age = (datetime.now(timezone.utc) - sent_at).total_seconds()
                if age > 120:
                    LOG.info('Ignored stale moderation command (age=%.0fs)', age)
                    return
            await op()
        except (ValueError, PermissionError, TelegramError) as exc:
            await self._error(update, exc)
        except Exception as exc:
            await self._error(update, exc)
        finally:
            raise ApplicationHandlerStop()

    async def ban(self, update, context):
        async def process():
            chat, me = await self._operator(update, action='ban')
            if not getattr(me, 'can_restrict_members', False):
                raise PermissionError('The bot needs Restrict members permission.')
            uid, name, unused = await self._target(update, context.args or [])
            await self._safe_target(chat.id, uid)
            await self.s.bot.ban_chat_member(chat.id, uid, revoke_messages=False)
            await self._say(update, f'{mention(uid,name)} Has Banned', reply_markup=markup(
                button('Unban', success=True, callback_data=f'mgmod:unban:{uid}')))
        await self._execute(update, process)

    async def mute(self, update, context):
        async def process():
            chat, me = await self._operator(update, action='mute')
            if not getattr(me, 'can_restrict_members', False):
                raise PermissionError('The bot needs Restrict members permission.')
            uid, name, rest = await self._target(update, context.args or [])
            await self._safe_target(chat.id, uid)
            settings = self.config(chat.id)
            length = duration(rest[0], settings['mute_minutes']) if rest else settings['mute_minutes']
            await self._mute_user(chat.id, uid, length)
            await self._say(update, f'{mention(uid,name)} Has Muted', reply_markup=markup(
                button('Unmute', success=True, callback_data=f'mgmod:unmute:{uid}')))
        await self._execute(update, process)

    async def _mute_user(self, chat_id, uid, minutes):
        until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        await self.s.bot.restrict_chat_member(chat_id, uid, mute_permissions(),
                                               until_date=until,
                                               use_independent_chat_permissions=True)

    async def tag_admin(self, update, context):
        # Promote to a real administrator with video-chat management only.

        # Telegram implicitly adds can_manage_chat whenever any right is set.
        # Legacy is_tag_admin flag is retained for database compatibility;
        # It records the /adm video-chat baseline in this module.
        async def process():
            chat, me = await self._operator(update, owner_only=True)
            if chat.type != 'supergroup':
                raise ValueError('Administrator promotion requires a supergroup.')
            if not getattr(me, 'can_promote_members', False):
                raise PermissionError('The bot needs Add new administrators permission.')
            if not getattr(me, 'can_manage_video_chats', False):
                raise PermissionError('The bot needs Manage video chats permission.')
            uid, name, rest = await self._target(update, context.args or [])
            from .handlers import OWNER_ID
            if uid in (self.s.bot.id, OWNER_ID):
                raise PermissionError('This account cannot be promoted by this command.')
            member = await self.s.bot.get_chat_member(chat.id, uid)
            if member.status == ChatMemberStatus.OWNER:
                raise PermissionError('Cannot modify the group owner.')
            existing = self._row('SELECT * FROM managed WHERE chat_id=? AND user_id=?',
                                 (chat.id, uid))
            if member.status == ChatMemberStatus.ADMINISTRATOR:
                if existing is None:
                    raise PermissionError('This administrator was not promoted by this module.')
                if not getattr(member, 'can_be_edited', False):
                    raise PermissionError('Telegram does not allow editing this administrator.')
            custom = title_safe(' '.join(rest) if rest else 'Admin')
            # /adm always applies only the minimum native admin baseline.
            # Internal /g permissions never influence Telegram promotion flags.
            granted = set()
            rights = {'can_manage_chat': True, 'can_manage_video_chats': True}
            promote_rights = limited_promote(rights)
            previously_admin = member.status == ChatMemberStatus.ADMINISTRATOR
            previous_rights = limited_promote(admin_rights(member)) if previously_admin else None
            await self.s.bot.promote_chat_member(chat.id, uid, **promote_rights)
            try:
                await self.s.bot.set_chat_administrator_custom_title(chat.id, uid, custom)
            except TelegramError:
                # If title-setting fails, restore former privileges; don't leave
                # an unexpectedly promoted account behind.
                try:
                    await self.s.bot.promote_chat_member(chat.id, uid,
                            **(previous_rights or limited_promote({})))
                except TelegramError:
                    LOG.exception('Admin title failed and privileges could not be reverted')
                raise
            self._run('''INSERT INTO managed(chat_id,user_id,is_tag_admin,flags,tag_title)
                VALUES(?,?,1,?,?) ON CONFLICT(chat_id,user_id)
                DO UPDATE SET is_tag_admin=1,flags=excluded.flags,
                              tag_title=excluded.tag_title''',
                (chat.id, uid, ','.join(sorted(granted)), custom))
            await self._say(update, f'{mention(uid,name)} Admin: {html.escape(custom)}')
        await self._execute(update, process)

    async def unadmin(self, update, context):
        """Demote only administrators promoted through MediaGuard /adm.

        Requires a group owner (or configured bot owner who is also admin),
        bot's can_promote_members and Telegram's can_be_edited authorization.
        Delegated /g permissions remain independent of native admin status.
        """
        async def process():
            chat, me = await self._operator(update, owner_only=True)
            if chat.type != 'supergroup':
                raise ValueError('Administrator demotion requires a supergroup.')
            if not getattr(me, 'can_promote_members', False):
                raise PermissionError('The bot needs Add new administrators permission.')
            uid, name, extra = await self._target(update, context.args or [])
            if extra:
                raise ValueError('Use /unadm @username or reply with /unadm.')
            from .handlers import OWNER_ID
            if uid in (self.s.bot.id, OWNER_ID, update.effective_user.id):
                raise PermissionError('This account cannot be demoted by this command.')
            member = await self.s.bot.get_chat_member(chat.id, uid)
            if member.status == ChatMemberStatus.OWNER:
                raise PermissionError('The group owner cannot be demoted.')
            if member.status != ChatMemberStatus.ADMINISTRATOR:
                raise ValueError('This user is not an administrator.')
            row = self._row('SELECT is_tag_admin FROM managed WHERE chat_id=? AND user_id=?', (chat.id, uid))
            if row is None or not bool(row['is_tag_admin']):
                raise PermissionError('This administrator was not promoted through /adm.')
            if not getattr(member, 'can_be_edited', False):
                raise PermissionError('Telegram does not allow the bot to edit this administrator.')
            # Telegram Bot API: False for every admin right demotes the user.
            # Do not pass native admin rights from /g: those are bot-only rights.
            demoted = await self.s.bot.promote_chat_member(
                chat_id=chat.id, user_id=uid, **limited_promote({}))
            if demoted is not True:
                raise ValueError('Telegram did not confirm administrator demotion.')
            # Clear only the managed /adm admin flag, never /g delegations.
            self._run('DELETE FROM managed WHERE chat_id=? AND user_id=?',
                      (chat.id, uid))
            await self._say(update, f'{mention(uid, name)} Removed as admin')
        await self._execute(update, process)

    async def grant(self, update, context):
        """Give a member a bot-only action, never native admin privileges."""
        async def process():
            chat, _ = await self._operator(update, owner_only=True)
            parts = list(context.args or [])
            if parts and parts[0].lower() == 'list':
                with closing(self._connect()) as con:
                    records = con.execute('''SELECT d.user_id,d.action,k.username,k.name FROM delegated_rights d
                        LEFT JOIN known k ON k.chat_id=d.chat_id AND k.user_id=d.user_id
                        WHERE d.chat_id=? ORDER BY d.user_id,d.action LIMIT 180''',
                        (chat.id,)).fetchall()
                access = {}
                for record in records:
                    key = int(record['user_id'])
                    entry = access.setdefault(key, {'name': record['username'] or record['name'] or str(key),
                                                    'actions': []})
                    entry['actions'].append(record['action'])
                lines = ['<b>Delegated staff</b>']
                for uid, item in list(access.items())[:50]:
                    line = f'{mention(uid,item["name"])}: {html.escape(", ".join(item["actions"]))}'
                    if sum(len(x) + 1 for x in lines) + len(line) > 3600:
                        lines.append('More delegated users are available in the database.')
                        break
                    lines.append(line)
                if len(lines) == 1:
                    lines.append('No delegated permissions.')
                await self._say(update, '\n'.join(lines))
                return
            if parts and parts[0].lower() == 'perms':
                uid, name, remaining = await self._target(update, parts[1:])
                if remaining:
                    raise ValueError('Use /g perms @username.')
                rights = self.delegated_actions(chat.id, uid)
                await self._say(update, f'{mention(uid,name)}: {html.escape(", ".join(rights) if rights else "No delegated permissions")}')
                return
            if not parts or parts[0].lower() not in DELEGATED_ACTIONS:
                raise ValueError('Use /g mute|ban|delete @username, /g list or /g perms @username.')
            action = parts.pop(0).lower()
            uid, name, extra = await self._target(update, parts)
            if extra:
                raise ValueError('Unexpected arguments. Use /g action @username.')
            from .handlers import OWNER_ID
            if uid in (self.s.bot.id, OWNER_ID, update.effective_user.id):
                raise PermissionError('This user cannot receive delegated permissions.')
            member = await self.s.bot.get_chat_member(chat.id, uid)
            if member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.BANNED, ChatMemberStatus.LEFT):
                raise PermissionError('The target must be a group member.')
            self.set_delegation(chat.id, uid, action, update.effective_user.id)
            await self._say(update, f'{mention(uid,name)} Granted: {action.title()}')
        await self._execute(update, process)

    async def ungrant(self, update, context):
        """Revoke delegated actions without touching native admin rights."""
        async def process():
            chat, _ = await self._operator(update, owner_only=True)
            args = list(context.args or [])
            action = None
            if args and args[0].lower() in DELEGATED_ACTIONS:
                action = args.pop(0).lower()
            uid, name, extra = await self._target(update, args)
            if extra:
                raise ValueError('Unexpected arguments. Use /ung [action] @username.')
            old = self.delegated_actions(chat.id, uid)
            if not old:
                raise ValueError('This user has no delegated permissions.')
            if action is not None and action not in old:
                raise ValueError('This permission was not granted.')
            self.remove_delegation(chat.id, uid, action)
            label = action.title() if action else 'All'
            await self._say(update, f'{mention(uid,name)} Revoked: {label}')
        await self._execute(update, process)

    async def remove_message(self, update, context):
        """/rm is the only bot-mediated action for delegated delete rights."""
        async def process():
            chat, me = await self._operator(update, action='delete')
            if not getattr(me, 'can_delete_messages', False):
                raise PermissionError('The bot needs Delete messages permission.')
            reply = getattr(update.effective_message, 'reply_to_message', None)
            if reply is None:
                raise ValueError('Reply to the message that should be deleted.')
            target = getattr(reply, 'from_user', None)
            if target is not None:
                from .handlers import OWNER_ID
                if target.id in (self.s.bot.id, OWNER_ID):
                    raise PermissionError('This message cannot be removed.')
                member = await self.s.bot.get_chat_member(chat.id, target.id)
                if member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
                    raise PermissionError('Administrator messages cannot be removed.')
            if getattr(reply, 'sender_chat', None) is not None:
                raise PermissionError('Anonymous or channel messages require a group administrator.')
            await self.s.bot.delete_message(chat.id, reply.message_id)
            # Keep output minimal; a delegated cleaner is not a Telegram admin.
        await self._execute(update, process)

    async def panel(self, update, context):
        async def process():
            chat, _ = await self._operator(update)
            await self._say(update, self._panel_text(chat.id),
                            reply_markup=self._panel_buttons(chat.id))
        await self._execute(update, process)

    def _panel_text(self, cid):
        cfg=self.config(cid)
        return ('<b>Moderation</b>\n\n'
                f'Links: {cfg["link_action"].title()}\n'
                f'Forwards: {cfg["forward_action"].title()}\n'
                f'Mute: {cfg["mute_minutes"]} min')

    def _panel_buttons(self, cid):
        cfg=self.config(cid)
        link_next={'off':'delete','delete':'mute','mute':'off'}[cfg['link_action']]
        forward_next={'off':'delete','delete':'mute','mute':'off'}[cfg['forward_action']]
        duration_next={10:60,60:360,360:1440,1440:10}.get(cfg['mute_minutes'],60)
        return markup(
            button(f'Links: {cfg["link_action"].title()}', callback_data=f'mgmod:rule:link_action:{link_next}'),
            button(f'Forwards: {cfg["forward_action"].title()}', callback_data=f'mgmod:rule:forward_action:{forward_next}'),
            button(f'Mute: {cfg["mute_minutes"]} min', callback_data=f'mgmod:rule:mute_minutes:{duration_next}'),
            button('Done', callback_data='mgmod:done', success=True),
        )

    async def callback(self, update, context):
        q=update.callback_query
        if q is None:
            return
        try:
            chat = self._group(update)
            action = (q.data or '').split(':')
            if len(action)<2 or action[0]!='mgmod':
                return
            if action[1]=='noop':
                await q.answer('Already completed.')
                return
            required = {'unban':'ban', 'unmute':'mute'}.get(action[1])
            _, me = await self._operator(update, action=required)
            if action[1] == 'rule':
                if len(action)!=4:
                    raise ValueError('Invalid panel action.')
                key, val=action[2],action[3]
                value=int(val) if key=='mute_minutes' and val.isdecimal() else val
                async with self._lock:
                    self.set_rule(chat.id,key,value)
                    await q.answer('Updated.')
                    await q.edit_message_text(self._panel_text(chat.id), parse_mode='HTML',
                                              reply_markup=self._panel_buttons(chat.id))
            elif action[1]=='done':
                await q.answer('Saved.')
                await q.edit_message_reply_markup(reply_markup=None)
            elif action[1] in ('unban','unmute'):
                if len(action)!=3 or not action[2].isdecimal():
                    raise ValueError('Invalid target.')
                if not getattr(me, 'can_restrict_members',False):
                    raise PermissionError('Bot needs Restrict members permission.')
                uid=int(action[2])
                async with self._lock:
                    if action[1]=='unban':
                        member=await self.s.bot.get_chat_member(chat.id,uid)
                        if member.status == ChatMemberStatus.BANNED:
                            await self.s.bot.unban_chat_member(chat.id,uid,only_if_banned=True)
                        label='No more banned'
                    else:
                        member=await self.s.bot.get_chat_member(chat.id,uid)
                        if member.status == ChatMemberStatus.RESTRICTED:
                            info=await self.s.bot.get_chat(chat.id)
                            await self.s.bot.restrict_chat_member(chat.id,uid,
                                    restore_permissions(info),
                                    use_independent_chat_permissions=True)
                        label='No more muted'
                    await q.answer('Updated.')
                    await q.edit_message_reply_markup(reply_markup=markup(
                        button(label, callback_data='mgmod:noop', success=True)))
            else:
                await q.answer('Unknown action.', show_alert=True)
        except (ValueError, PermissionError, TelegramError) as exc:
            await q.answer(str(exc)[:180], show_alert=True)
        except Exception:
            LOG.exception('Moderation callback failed')
            await q.answer('Action failed. Check group permissions.',show_alert=True)
        finally:
            raise ApplicationHandlerStop()

    async def _owner_contact(self):
        from .handlers import OWNER_ID
        if self._profile is not None:
            return self._profile
        try:
            profile=await self.s.bot.get_chat(OWNER_ID)
            username=getattr(profile,'username',None)
            if username and re.fullmatch('[A-Za-z0-9_]{5,32}',username):
                self._profile=(f'https://t.me/{username}',f'@{username}')
            else:
                self._profile=(f'tg://user?id={OWNER_ID}',mention(OWNER_ID,'admin'))
        except TelegramError:
            self._profile=(f'tg://user?id={OWNER_ID}',mention(OWNER_ID,'admin'))
        return self._profile

    async def _notice(self, chat_id, user_id, kind):
        key=(chat_id,user_id,kind)
        t=time.monotonic()
        if t-self._notice_last.get(key,0)<25:
            return
        if len(self._notice_last)>8192:
            self._notice_last.clear()
        self._notice_last[key]=t
        url, profile=await self._owner_contact()
        try:
            await self.s.bot.send_message(chat_id,
                f'For promos DM admin\n{profile}', parse_mode='HTML',
                reply_markup=markup(button('contact', url=url, success=True)))
        except TelegramError:
            LOG.warning('Could not send moderation contact notice',exc_info=True)

    async def guard(self, update, context):
        message = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if not chat or chat.type not in ('group','supergroup') or not message or not user:
            return
        key=(chat.id,user.id)
        now=time.monotonic()
        if now-self._seen_recent.get(key,0)>60:
            # sqlite3 is synchronous. Moving writes off the event-loop prevents
            # group traffic from stalling /play, /screen and callbacks.
            await asyncio.to_thread(self.save_user, chat.id, user)
            if len(self._seen_recent)>8192:
                self._seen_recent.clear()
            self._seen_recent[key]=now
        # A cached rule lookup is cheap; on a miss SQLite runs off-loop.
        cached = self._rule_cache.get(chat.id)
        if cached and now - cached[0] < 30:
            config = dict(cached[1])
        else:
            config = await asyncio.to_thread(self.config, chat.id)
        flag_link = config['link_action']!='off' and find_link(message)
        flag_forward = config['forward_action']!='off' and forwarded_from_forbidden(message)
        if not (flag_link or flag_forward):
            return
        try:
            member=await self.s.bot.get_chat_member(chat.id,user.id)
            if member.status in (ChatMemberStatus.OWNER,ChatMemberStatus.ADMINISTRATOR):
                return
            me=await self.s.bot.get_chat_member(chat.id,self.s.bot.id)
            if not getattr(me,'can_delete_messages',False):
                LOG.warning('Cannot delete prohibited content: bot lacks permission')
                return
            await self.s.bot.delete_message(chat.id,message.message_id)
            action='mute' if ((flag_forward and config['forward_action']=='mute') or
                              (flag_link and config['link_action']=='mute')) else 'delete'
            try:
                if action=='mute' and getattr(me,'can_restrict_members',False):
                    await self._mute_user(chat.id,user.id,config['mute_minutes'])
                    await self.s.bot.send_message(chat.id,
                        f'{mention(user.id, user.username or user.full_name)} Has Muted',
                        parse_mode='HTML',
                        reply_markup=markup(button('Unmute',success=True,
                            callback_data=f'mgmod:unmute:{user.id}')))
                elif flag_link:
                    await self._notice(chat.id,user.id,'link')
            except TelegramError:
                LOG.warning('Removed prohibited message but follow-up action failed',exc_info=True)
            # A deleted message must not be counted by XP or sent to other handlers.
            raise ApplicationHandlerStop()
        except ApplicationHandlerStop:
            raise
        except TelegramError as exc:
            LOG.warning('Moderation API error: %s',type(exc).__name__)
            # Avoid suppressing XP on failure to delete.

    def install(self, app):
        # First moderation group blocks link/forward spam before XP and media
        # collectors; independent commands run at -1, then stop propagation.
        app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.ALL,
                                       self.guard),group=-2)
        for key,func in (
            ('k', self.ban), ('m', self.mute), ('adm',self.tag_admin), ('unadm',self.unadmin),
            ('g',self.grant),('ung',self.ungrant),('rm',self.remove_message),
            ('mod',self.panel),('z',self.panel),
        ):
            app.add_handler(CommandHandler(key,func),group=-1)
        app.add_handler(CallbackQueryHandler(self.callback,pattern=r'^mgmod:'),group=-1)

    async def publish_commands(self):
        additions=(
            ('k','Ban a member'),('m','Mute a member'),('adm','Promote with video chats and title'),
            ('unadm','Remove a bot-promoted administrator'),
            ('g','Delegate a bot moderation action'),('ung','Revoke delegated actions'),
            ('rm','Remove a replied-to message'),
            ('mod','Open moderation settings'),('z','Moderation settings'),
        )
        for scope in (BotCommandScopeAllChatAdministrators(),):
            old=await self.s.bot.get_my_commands(scope=scope)
            used={v.command for v in old}
            merged=list(old)+[BotCommand(name,desc) for name,desc in additions if name not in used]
            await self.s.bot.set_my_commands(merged[:100],scope=scope)
        from .handlers import OWNER_ID
        scope=BotCommandScopeChat(chat_id=OWNER_ID)
        old=await self.s.bot.get_my_commands(scope=scope)
        used={v.command for v in old}
        await self.s.bot.set_my_commands((list(old)+[
            BotCommand(name,desc) for name,desc in additions if name not in used])[:100],scope=scope)


def install(app, service):
    extension=ModerationExtension(service)
    service.moderation_v625=extension
    from .adm_network_v62860 import install_overrides as _adm60_install_overrides  # BEHANC_ADM60
    _adm60_install_overrides(extension)
    extension.install(app)
    return extension
