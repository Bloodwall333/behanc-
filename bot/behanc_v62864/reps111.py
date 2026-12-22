"""/reps: TOP 10 reputation board drawn with the shared UI kit.

Read-only UI for /reps; same per-chat scores and 12-hour decay from REP101.
No modifications to points, daily-vote limits, promotions, or admin rights.
"""
from __future__ import annotations

import asyncio
from io import BytesIO
import logging
import time
import unicodedata

from telegram import InputFile
from telegram.error import RetryAfter, BadRequest, Forbidden
from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler, filters
from .store import Store

LOG = logging.getLogger('behanc.reps111')
NAME_LIMIT = 100


def _clean(text: str | None) -> str:
    value = unicodedata.normalize('NFC', str(text or ''))
    value = ''.join(' ' if unicodedata.category(c) in ('Cc','Cf','Zl','Zp') else c for c in value)
    return ' '.join(value.split())[:NAME_LIMIT]


def render(rows: list[dict]) -> bytes:
    """/reps top 10 (bot.ui.renders). Rows: user, name, username, points[, avatar]."""
    from ..ui.renders import reps_top10
    return reps_top10(rows)


def _top(self, chat: int) -> list[dict]:
    """Run inside Store.call's exclusive SQLite executor, applying REP101 decay."""
    now=time.time()
    with self.db:
        found=self.db.execute('''SELECT s.user, s.points, m.name, m.username
                 FROM scores s LEFT JOIN members m
                 ON s.chat=m.chat AND s.user=m.user
                 WHERE s.chat=?''',(int(chat),)).fetchall()
        rows=[]
        for row in found:
            uid=int(row['user'])
            value=int(self._decay_one(int(chat),uid,now))
            if value>0:
                rows.append({'user':uid,'name':row['name'] or '',
                             'username':row['username'] or '', 'points':value})
    rows.sort(key=lambda x:(-x['points'],x['user']))
    return rows[:10]


class Board:
    def __init__(self,obj):
        self.obj=obj
        self.bot=obj.r.bot
        self.sem=asyncio.Semaphore(2)

    async def _refresh(self,chat: int,row: dict):
        """Best-effort identity refresh; cached DB values remain fallback."""
        async with self.sem:
            try:
                member=await asyncio.wait_for(self.bot.get_chat_member(chat,row['user']),timeout=2.2)
                user=getattr(member,'user',None)
                if user and int(getattr(user,'id',0))==row['user']:
                    full=_clean(getattr(user,'full_name',''))
                    handle=_clean(getattr(user,'username',''))
                    if full:row['name']=full
                    row['username']=handle
            except (RetryAfter,Forbidden,BadRequest,asyncio.TimeoutError):pass
            except Exception as exc:LOG.debug('name lookup unavailable: %s',type(exc).__name__)
        return row

    async def _avatar(self,row: dict):
        """Best-effort profile photo; initials are drawn when it is missing."""
        try:
            from ..mg114_photos import photo_bytes
            row['avatar']=await photo_bytes(self.bot,int(row['user']))
        except Exception:
            row['avatar']=None

    async def command(self,update,context):
        msg=getattr(update,'effective_message',None)
        chat=getattr(update,'effective_chat',None)
        if not msg or not chat or chat.type not in ('group','supergroup'):
            raise ApplicationHandlerStop
        if not getattr(self.obj,'ready',False):
            raise ApplicationHandlerStop
        try:
            rows=await self.obj.db.call('reps111_top',chat.id)
            if not rows:
                await msg.reply_text('nobody has rep yet...\n\nreply to someone with /rep',do_quote=False)
                raise ApplicationHandlerStop
            await asyncio.gather(*(self._refresh(chat.id,row) for row in rows),
                                 *(self._avatar(row) for row in rows))
            jpg=await asyncio.to_thread(render,rows)
            photo=InputFile(BytesIO(jpg),filename='reputation.jpg')
            await self.bot.send_photo(chat_id=chat.id,photo=photo)
        except ApplicationHandlerStop:raise
        except Exception:
            LOG.exception('REPS leaderboard render failed')
            try:await msg.reply_text("couldn't draw the rep top\n\nupd: try again in a bit",do_quote=False)
            except Exception:pass
        raise ApplicationHandlerStop

    async def bare(self,update,context):
        msg=getattr(update,'message',None)
        if not msg or getattr(update,'edited_message',None) or getattr(msg,'via_bot',None) or getattr(msg,'forward_origin',None):
            return
        if str(getattr(msg,'text','')).strip().lower()!='reps':return
        import os
        if os.getenv('BEHANC_PLAIN_COMMANDS','0').strip().lower() in ('0','off','false'):return
        await self.command(update,context)


def install(obj):
    if getattr(obj,'_reps111',None):return obj._reps111
    Store._reps111_top=_top
    board=Board(obj)
    h1=CommandHandler('reps',board.command)
    h2=MessageHandler(filters.TEXT & ~filters.COMMAND,board.bare)
    obj.r.app.add_handler(h1,group=-1_000_024)
    obj.r.app.add_handler(h2,group=-1_000_025)
    obj.r.wrap_handler(h1)
    obj.r.wrap_handler(h2)
    obj._reps111=board
    return board
