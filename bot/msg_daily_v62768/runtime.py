"""Install /msg without touching GC accounting or the voice engine."""
from __future__ import annotations
import asyncio
import io
import logging
from datetime import datetime
from time import monotonic
from telegram.ext import CommandHandler
from .stats import TZ,read_snapshot
from .render import render_card

LOG=logging.getLogger('media_guard.msg_daily_v62768')

class DailyMessages:
    def __init__(self,service):
        self.service=service
        self._busy=set()
        self._slots=asyncio.Semaphore(2)
        self._photo_sema=asyncio.Semaphore(4)

    async def show(self,update,context):
        chat=getattr(update,'effective_chat',None)
        msg=getattr(update,'effective_message',None)
        if not chat or not msg or chat.type not in ('group','supergroup'):
            return
        cid=int(chat.id)
        if cid in self._busy:
            return  # suppress duplicate concurrent rendering, no user-facing spam
        self._busy.add(cid)
        started=monotonic()
        try:
            # Freeze time once per command. No midnight race across I/O.
            at=datetime.now(TZ)
            gc=self.service.gc
            # If an observer was skipped, record the command itself once.
            # The gc_seen primary key makes this operation idempotent.
            from ..gc.controller import is_countable
            if is_countable(msg):
                person=msg.from_user
                await gc.db.record(cid,msg.message_id,person.id,person.full_name,
                                   person.username,int(msg.date.timestamp()) if msg.date else int(at.timestamp()))
            else:
                await gc.db.activate(cid,int(at.timestamp()))
            data=await read_snapshot(gc.db,cid,at)
            # Fetch the genuine group avatar through existing bounded photo cache.
            async with self._photo_sema:
                avatar=await gc._photo(cid,is_group=True)
            async with self._slots:
                photo=await asyncio.to_thread(render_card,chat.title or 'Group',data,avatar)
            bio=io.BytesIO(photo)
            bio.name='behanc_daily_messages.jpg'
            # One independent photo, no reply, caption, keyboard or progress message.
            await context.bot.send_photo(chat_id=cid,photo=bio,
                                         read_timeout=55,write_timeout=75,connect_timeout=12)
            LOG.info('/msg sent chat=%s observed=%s day=%s elapsed=%.3fs',
                     cid,data.observed,data.date_key,monotonic()-started)
        except Exception as exc:
            # Never auto-retry an ambiguous send (otherwise duplicate pictures).
            LOG.exception('/msg failed chat=%s error=%s',cid,type(exc).__name__)
        finally:
            self._busy.discard(cid)

def install(app,service):
    extension=DailyMessages(service)
    # Group -100 belongs to MultiGroup.route_guard (filters.ALL), which consumes
    # the first matching handler of that priority. Place /msg in the next
    # priority group so admission runs first and the command remains reachable.
    app.add_handler(CommandHandler('msg',extension.show),group=-99)
    # Avoid public menu overflow (Bot_commands_too_much): registering handler
    # suffices for execution; no setMyCommands side effects.
    service.msg_daily=extension
    LOG.info('BEHANC /msg installed | source=gc_daily | timezone=America/Bahia')
    return extension
