"""Telegram /gc and /messages extension. One image, no command changes elsewhere."""
from __future__ import annotations
from ..incident_core_v62842 import GROUP as INTEGRITY_GROUP42  # MG42_INTEGRITY
from ..mg114_photos import photo_bytes as _mg114_photo_bytes  # MG114_PHOTO_IMPORT
import asyncio
import io
import logging
import time
from pathlib import Path

from telegram.ext import CommandHandler, MessageHandler, filters
from .store import GroupCounter
from .render import render_gc

LOG = logging.getLogger('media_guard.gc')


def is_countable(msg):
    """Count observed human messages, never bot or service updates."""
    if msg is None or getattr(msg, 'from_user', None) is None:
        return False
    if getattr(msg.from_user, 'is_bot', False):
        return False
    if getattr(msg, 'sender_chat', None) is not None:
        return False  # Channel/anonymous posts have no verifiable user ID.
    if any(getattr(msg, attr, None) for attr in (
        'new_chat_members','left_chat_member','migrate_to_chat_id','migrate_from_chat_id',
        'pinned_message','new_chat_title','new_chat_photo','delete_chat_photo',
        'group_chat_created','supergroup_chat_created','channel_chat_created',
        'video_chat_started','video_chat_ended','video_chat_participants_invited')):
        return False
    return any(getattr(msg, attr, None) is not None for attr in (
        'text','photo','video','audio','voice','document','sticker','animation','video_note',
        'poll','dice','contact','location','venue','game','invoice','successful_payment',
        'paid_media','story','caption'))


class GCController:
    def __init__(self, service):
        self.service = service
        self.db = GroupCounter(Path(service.config.data_dir) / 'gc' / 'messages.sqlite3')
        self._render_slots = asyncio.Semaphore(2)
        self._image_cache = {}  # Bounded size, time-limited (no user photos persisted).
        self._last_command = {}

    def install(self, app):
        # An exclusive, earliest handler group makes accounting independent from
        # earlier moderation or command handlers. Exactly-once is enforced by GC DB.
        observed_groups = list(getattr(app, 'handlers', {}) or {})
        capture_group = min([0, *observed_groups]) - 1
        app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.UpdateType.MESSAGE, self.track), group=capture_group)
        LOG.info('gc message observer registered | group=%s', capture_group)
        app.add_handler(CommandHandler(['gc', 'messages'], self.show))
        app.add_handler(CommandHandler('gcstatus', self.status))
        # Replace only XP's original /im handler with the clean single-card UI.
        from .im import IMController
        self.im=IMController(self)
        self.im.install(app)
        from .. import handlers
        for alias, description in (
            ('gc', 'Show observed group messages'),
            ('messages', 'Show observed group messages')):
            if not any(item[0] == alias for item in handlers.COMMON):
                handlers.COMMON.append((alias,description))
        if not any(item[0] == 'gcstatus' for item in handlers.OWNER_ONLY):
            handlers.OWNER_ONLY.append(('gcstatus','Inspect observed message tracking'))

    async def open(self):
        await self.db.open()

    async def close(self):
        await self.db.close()
        self._image_cache.clear()

    async def track(self, update, context):
        # This group does not consume the update; normal command handlers still run.
        msg = getattr(update, 'message', None)
        if getattr(getattr(msg, 'chat', None), 'id', None) != INTEGRITY_GROUP42:return
        if not is_countable(msg):
            return
        chat = getattr(msg, 'chat', None)
        if chat is None or chat.type not in ('group','supergroup'):
            return
        try:
            await self.db.record(chat.id, msg.message_id, msg.from_user.id,
                                 msg.from_user.full_name, msg.from_user.username,
                                 int(msg.date.timestamp()) if msg.date else None)
        except Exception:
            LOG.exception('gc observation failed (not blocking other handlers)')
        if msg.date and time.time()-msg.date.timestamp()>300 and (getattr(msg, "text", None) or "").startswith("/"):
            from telegram.ext import ApplicationHandlerStop
            raise ApplicationHandlerStop

    async def _photo(self, entity_id, *, is_group):
        from ..profile_photos_v62842 import photo_for_bot
        return await photo_for_bot(self.service.bot, entity_id, is_group=is_group)

    # MG6277_GC_TIMEOUTS; allow slow Bot API responses without retrying ambiguous sends
    async def show(self, update, context):
        msg=getattr(update,'effective_message',None)
        chat=getattr(update,'effective_chat',None)
        if msg is None or chat is None or chat.type not in ('group','supergroup'):
            return  # Strict group-only; no unrelated output in PM.
        cid=chat.id
        now=time.monotonic()
        if now-self._last_command.get(cid,-1e10)<8:
            return  # Prevent 1536x864 renders on command spam.
        self._last_command[cid]=now
        try:
            # Persist a real observation start even if there were no earlier
            # messages visible to the bot (for example, privacy mode on).
            await self.db.activate(cid, int(msg.date.timestamp()) if msg.date else None)
            # A /gc request is also a human message. Guard against an observer
            # not seeing it (handler registration/order); no double-counting.
            if is_countable(msg):
                await self.db.record(cid,msg.message_id,msg.from_user.id,
                                     msg.from_user.full_name,msg.from_user.username,
                                     int(msg.date.timestamp()) if msg.date else None)
            snapshot=await self.db.snapshot(cid)
            top=snapshot['top']
            # Never stall the group for a missing image: all requests bounded.
            ids=[('group',cid)]+[('user',m['user_id']) for m in top]
            from ..native_avatar_v62881 import real_name
            async def named(m):
                m=dict(m);m['name'],m['username']=await real_name(context.bot,cid,int(m['user_id']),m.get('name'),m.get('username'))
                return m
            shots,top=await asyncio.gather(asyncio.gather(*(self._photo(i,is_group=(kind=='group')) for kind,i in ids)),
                                           asyncio.gather(*(named(m) for m in top)))
            async with self._render_slots:
                photo=await asyncio.to_thread(render_gc,
                    chat.title or 'group',snapshot['total'],snapshot['first_at'],
                    top,shots[0],shots[1:])
            bio=io.BytesIO(photo)
            bio.name='group_messages.jpg'
            try:
                await msg.reply_photo(photo=bio,read_timeout=60,write_timeout=90,
                                      connect_timeout=15)
            except Exception as exc:
                # Do not retry on ambiguous network timeouts: duplicate card risk.
                from telegram.error import BadRequest
                if isinstance(exc,BadRequest) and 'message to be replied not found' in str(exc).lower():
                    bio.seek(0)
                    await context.bot.send_photo(chat_id=cid,photo=bio,
                                                 read_timeout=60,write_timeout=90)
                else:
                    raise
        except Exception as exc:
            LOG.exception('gc image generation failed: %s',type(exc).__name__)
            # Users see no traceback. A single short error only if absolutely needed.


    async def status(self,update,context):
        """Owner-only integrity and delivery diagnostics, without private data."""
        msg=getattr(update,'effective_message',None)
        chat=getattr(update,'effective_chat',None)
        user=getattr(update,'effective_user',None)
        if msg is None or chat is None or chat.type not in ('group','supergroup'):
            return
        from ..xp.w_cover import W_COVER_ADMIN_ID
        if not user or int(user.id)!=int(W_COVER_ADMIN_ID):
            return
        try:
            await self.db.activate(chat.id,int(msg.date.timestamp()) if msg.date else None)
            if is_countable(msg):
                await self.db.record(chat.id,msg.message_id,msg.from_user.id,
                                     msg.from_user.full_name,msg.from_user.username,
                                     int(msg.date.timestamp()) if msg.date else None)
            report=await self.db.audit(chat.id)
            me=await asyncio.wait_for(context.bot.get_me(),timeout=6)
            can_read=getattr(me,'can_read_all_group_messages',None)
            read=('yes' if can_read else 'no' if can_read is False else 'unknown')
            from datetime import datetime
            from zoneinfo import ZoneInfo
            tz=ZoneInfo('America/Bahia')
            first=(datetime.fromtimestamp(report['first_at'],tz).strftime('%d/%m/%Y %H:%M')
                   if report['first_at'] else 'not yet recorded')
            check=('consistent' if report['users_total']==report['seen'] == report['group_total']
                   else 'requires inspection')
            lines=[
                'gc · tracking diagnostics',
                f"observed messages: {report['group_total']:,}",
                f"tracked message IDs: {report['seen']:,}",
                f"sum of members: {report['users_total']:,}",
                f"first observation: {first}",
                f"database: {check}",
                f"privacy mode disabled: {read}",
            ]
            if can_read is False:
                lines.append('tip: disable privacy mode in BotFather or promote the bot to administrator')
            await msg.reply_text('\n'.join(lines),do_quote=False)
        except Exception as exc:
            LOG.exception('gcstatus failed: %s',type(exc).__name__)
            await msg.reply_text('gc diagnostics unavailable',do_quote=False)
