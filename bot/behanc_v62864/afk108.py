"""BEHANC 6.29.08: local, persistent, low-overhead per-group AFK.

No service API, no periodic polling. Two read-only handler branches use in-memory
indexes; SQLite writes are performed via asyncio.to_thread. Per-chat status is
explicit and does not expose users across unrelated groups.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from contextlib import closing
import logging
from pathlib import Path
import re
import sqlite3
import time

from telegram import MessageEntity
from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler, filters

LOG = logging.getLogger('behanc.afk108')
USER_NAME = re.compile(r'^[A-Za-z][A-Za-z0-9_]{4,31}$')


@dataclass(frozen=True)
class Status:
    chat: int
    user: int
    label: str
    username: str
    start: float


def elapsed_text(seconds: float) -> str:
    minutes = max(0, int(seconds) // 60)
    if minutes < 1:
        return 'less than a minute'
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours} hour{"s" if hours != 1 else ""}' + (f' and {minutes} minute{"s" if minutes != 1 else ""}' if minutes else '')
    return f'{minutes} minute{"s" if minutes != 1 else ""}'


def ago_text(seconds: float) -> str:
    minutes = max(0, int(seconds) // 60)
    if minutes < 1:
        return '今'
    if minutes < 60:
        return f'{minutes} 分前'
    hours, rest = divmod(minutes, 60)
    if hours < 24:
        return f'{hours} 時間前' if rest == 0 else f'{hours} 時間 {rest} 分前'
    days, hours = divmod(hours, 24)
    return f'{days} 日前' if hours == 0 else f'{days} 日 {hours} 時間前'


def utf16(value):
    return len(value.encode('utf-16-le')) // 2


def entity_text(text: str, entity) -> str:
    """Telegram offsets are UTF-16 code units, not Python code points."""
    raw = (text or '').encode('utf-16-le')
    try:
        return raw[2 * entity.offset : 2 * (entity.offset + entity.length)].decode('utf-16-le')
    except (UnicodeError, AttributeError, TypeError, ValueError):
        return ''


class AFK:
    def __init__(self, app, service):
        self.app = app
        self.service = service
        self.dir = Path(service.config.data_dir) / 'behanc_afk108'
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.dir / 'state.sqlite3'
        self.status = {}
        self.handles = {}
        self.last_notice = {}
        self._write_lock = asyncio.Lock()
        self._init_store()

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.execute('PRAGMA busy_timeout=2000')
        return db

    def _init_store(self):
        with closing(self._connect()) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS afk
                          (chat INTEGER NOT NULL, user INTEGER NOT NULL,
                           label TEXT NOT NULL, username TEXT NOT NULL,
                           start REAL NOT NULL, PRIMARY KEY(chat,user))''')
            for row in db.execute('SELECT chat,user,label,username,start FROM afk'):
                item = Status(int(row[0]),int(row[1]),row[2],row[3],float(row[4]))
                self.status[(item.chat,item.user)] = item
                if item.username:
                    self.handles[(item.chat,item.username.casefold())] = item.user

    def _write(self, action: str, item: Status):
        with closing(self._connect()) as db, db:
            if action == 'on':
                db.execute('''INSERT INTO afk(chat,user,label,username,start) VALUES(?,?,?,?,?)
                              ON CONFLICT(chat,user) DO UPDATE SET label=excluded.label,
                              username=excluded.username,start=excluded.start''',
                           (item.chat,item.user,item.label,item.username,item.start))
            else:
                db.execute('DELETE FROM afk WHERE chat=? AND user=?',(item.chat,item.user))

    async def persist(self, action, item):
        # Concurrent updates are serialized on this instance and never block event loop.
        async with self._write_lock:
            await asyncio.to_thread(self._write, action, item)

    def _set_memory(self, item):
        old = self.status.get((item.chat, item.user))
        if old and old.username:
            self.handles.pop((old.chat, old.username.casefold()), None)
        self.status[(item.chat,item.user)] = item
        if item.username:
            self.handles[(item.chat,item.username.casefold())] = item.user

    def _forget_memory(self, item):
        self.status.pop((item.chat,item.user),None)
        if item.username:
            self.handles.pop((item.chat,item.username.casefold()),None)

    async def set_afk(self, update, context):
        user=update.effective_user
        chat=update.effective_chat
        msg=update.effective_message
        if not user or not chat or not msg or chat.type not in ('group','supergroup') or user.is_bot:
            return
        username = getattr(user,'username',None) or ''
        username = username if USER_NAME.fullmatch(username) else ''
        label = (getattr(user,'full_name',None) or username or str(user.id)).strip()[:80]
        item = Status(int(chat.id),int(user.id),label,username,time.time())
        try:
            await self.persist('on',item)
        except (sqlite3.Error,OSError) as exc:
            LOG.warning('AFK persistence failed: %s',type(exc).__name__)
            await msg.reply_text('AFK temporarily unavailable.',do_quote=False)
            raise ApplicationHandlerStop
        self._set_memory(item)
        await msg.reply_text("You're now AFK.",do_quote=False)
        raise ApplicationHandlerStop

    def _mentions(self, msg, chat_id):
        ids = set()
        reply = getattr(getattr(msg,'reply_to_message',None),'from_user',None)
        if reply:
            ids.add(int(reply.id))
        for body, entities in ((getattr(msg,'text',None),getattr(msg,'entities',None)),
                               (getattr(msg,'caption',None),getattr(msg,'caption_entities',None))):
            if not body or not entities:
                continue
            for ent in entities:
                kind = str(getattr(ent,'type',''))
                if kind in ('text_mention','textMention') and getattr(ent,'user',None):
                    ids.add(int(ent.user.id))
                elif kind == 'mention':
                    name = entity_text(body,ent)
                    if name.startswith('@'):
                        uid = self.handles.get((chat_id,name[1:].casefold()))
                        if uid:
                            ids.add(uid)
        return ids

    @staticmethod
    def _return_message(user, seconds):
        username = getattr(user, 'username', None) or ''
        suffix = '@'+username if USER_NAME.fullmatch(username) else (getattr(user,'full_name',None) or 'User')[:80]
        prefix = f'Hello back, you were AFK for {elapsed_text(seconds)}.'
        text = f'{prefix} {suffix}'
        if suffix.startswith('@'):
            marker=MessageEntity(MessageEntity.MENTION,offset=utf16(prefix+' '),length=utf16(suffix))
        else:
            marker=MessageEntity(MessageEntity.TEXT_MENTION,offset=utf16(prefix+' '),length=utf16(suffix),user=user)
        return text,[marker]

    async def on_message(self, update, context):
        msg = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if not msg or not user or not chat or chat.type not in ('group','supergroup') or user.is_bot:
            return
        # Never hijack commands or regular sentences; only exact bare "afk".
        content = (getattr(msg,'text',None) or '').strip()
        if content.casefold() == 'afk':
            return await self.set_afk(update,context)
        chat_id = int(chat.id)
        uid = int(user.id)
        key = (chat_id,uid)
        current = self.status.get(key)
        if current:
            # /afk itself was processed by the dedicated command handler.
            if content.split(' ',1)[0].lower() == '/afk':
                return
            try:
                await self.persist('off',current)
            except (sqlite3.Error,OSError) as exc:
                LOG.warning('AFK return persistence failed: %s',type(exc).__name__)
                return
            self._forget_memory(current)
            text, entities = self._return_message(user,time.time()-current.start)
            await msg.reply_text(text, entities=entities,do_quote=True)
            return
        # No message query or network work when nobody in group is AFK.
        if not self.status:
            return
        now=time.time()
        for target in sorted(self._mentions(msg,chat_id)):
            if target == uid:
                continue
            item=self.status.get((chat_id,target))
            if item is None:
                continue
            throttle = (chat_id,uid,target)
            if now-self.last_notice.get(throttle,0) < 35:
                continue
            self.last_notice[throttle] = now
            await msg.reply_text(f'{item.label} is AFK · {ago_text(now-item.start)}',do_quote=True)
            # Avoid excessive fanout on messages with dozens of mentions.
            break


def install(app, service):
    if getattr(service,'_behanc_afk108',None) is not None:
        return service._behanc_afk108
    obj = AFK(app,service)
    # Separate handler groups: CommandHandler('/afk') takes priority; the
    # generic message listener does not block other commands or modules.
    app.add_handler(CommandHandler('afk',obj.set_afk),group=-1_250_002)
    app.add_handler(MessageHandler(filters.ALL,obj.on_message),group=-1_250_001)
    service._behanc_afk108=obj
    LOG.info('AFK108 enabled: persistent /afk, bare afk, return and mention notices')
    return obj
