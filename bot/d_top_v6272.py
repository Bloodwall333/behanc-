"""Read-only /d Top 3 daily ranking; no XP mutation and no chat-reply dependency."""
from __future__ import annotations
from .mg114_photos import photo_bytes as _mg114_photo_bytes  # MG114_PHOTO_IMPORT
import asyncio
from contextlib import closing
from datetime import datetime
import io
import logging
import os
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo
from telegram.ext import ApplicationHandlerStop, CommandHandler
from telegram.error import TelegramError

def render_top3(rows, photos=(), *, date_text, icon='', title='Top 3 Chatters', backdrop=None):
    """/d image (bot.ui.renders.podium). ``icon``/``title`` kept for old callers."""
    from .rankings_glass_v62844.top3 import render
    avatars = photos if isinstance(photos, dict) else {int(r['user_id']): p for r, p in zip(rows, photos or ())}
    return render(rows, avatars, date_text, backdrop=backdrop)


LOG=logging.getLogger('media_guard.d_top_v6272')
MAX_AVATAR=2_000_000

def local_time():
    try: z=ZoneInfo(os.environ.get('GC_TIMEZONE','America/Bahia'))
    except (KeyError,ValueError): z=ZoneInfo('America/Bahia')
    return datetime.now(z)

def read_top3(path,chat_id,day):
    """Query only observed daily messages in this group. No invented totals."""
    path=Path(path)
    if not path.is_file():return None
    uri='file:'+path.resolve().as_posix()+'?mode=ro'
    with closing(sqlite3.connect(uri,uri=True,timeout=4)) as db:
        db.execute('PRAGMA query_only=ON')
        try:
            rows=db.execute('''SELECT d.user_id, COALESCE(u.name,'member') AS name,
                            u.username, d.messages
                            FROM gc_daily AS d
                            LEFT JOIN gc_users AS u
                            ON u.chat_id=d.chat_id AND u.user_id=d.user_id
                            WHERE d.chat_id=? AND d.day=? AND d.messages>0
                            ORDER BY d.messages DESC, d.user_id ASC LIMIT 3''',
                            (int(chat_id),str(day))).fetchall()
        except sqlite3.OperationalError as exc:
            if 'no such table' in str(exc):return None
            raise
    return [dict(user_id=int(uid),name=str(name or 'member'),username=handle,
                 messages=max(0,int(messages))) for uid,name,handle,messages in rows]

class DTop:
    def __init__(self,service):
        self.s=service
        self.last={}
        self.photos={}
        self.slots=asyncio.Semaphore(1) # reserve CPU for real-time screen/voice

    async def _photo(self,uid):
        # MG114_PHOTO: shared real Telegram profile lookup.
        return await _mg114_photo_bytes(self.s.bot,int(uid),is_group=False)

    async def command(self,update,context):
        chat=update.effective_chat
        msg=update.effective_message
        if chat is None or msg is None or chat.type not in ('supergroup','group'):
            return
        # Command handler in group -1: process before legacy group-0 /d,
        # without responding to a slash message deleted by Group Help.
        now=time.monotonic()
        if now-self.last.get(chat.id,-1e10)<6:
            raise ApplicationHandlerStop()
        self.last[chat.id]=now
        bot=getattr(context,'bot',self.s.bot)
        options={'chat_id':chat.id}
        topic=getattr(msg,'message_thread_id',None)
        if topic is not None:options['message_thread_id']=topic
        try:
            when=local_time()
            path=Path(self.s.config.data_dir)/'gc'/'messages.sqlite3'
            top=await asyncio.to_thread(read_top3,path,chat.id,when.strftime('%Y-%m-%d'))
            if top is None:
                await bot.send_message(text='Daily statistics are not available yet. Enable /gc tracking.',**options)
                raise ApplicationHandlerStop()
            photos=await asyncio.gather(*(self._photo(row['user_id']) for row in top))
            args=getattr(context,'args',None) or ()
            icon=(str(args[0])[:4] if len(args)==1 and 1<=len(str(args[0]))<=4 and
                  not any(ch in str(args[0]) for ch in '<>{}\\/') else '')
            date_text=f'{when:%B} {when.day}, {when.year}'
            from .ultraviolet.runtime import read_banner  # /dcover, shown dimmed behind the podium
            banner=await asyncio.to_thread(read_banner,self.s.config.data_dir,chat.id)
            async with self.slots:
                raw=await asyncio.to_thread(render_top3,top,photos,date_text=date_text,icon=icon,backdrop=banner)
            pic=io.BytesIO(raw)
            pic.name='daily_top3.jpg'
            await bot.send_photo(photo=pic,connect_timeout=10,read_timeout=35,write_timeout=45,**options)
        except ApplicationHandlerStop:
            raise
        except Exception as exc:
            LOG.exception('/d image failed (%s)',type(exc).__name__)
            # Sending may have succeeded on an ambiguous timeout. Do not retry.
        raise ApplicationHandlerStop()

def install(app,service):
    top=DTop(service)
    app.add_handler(CommandHandler('d',top.command),group=-1)
    service.d_top_v6272=top
    return top
