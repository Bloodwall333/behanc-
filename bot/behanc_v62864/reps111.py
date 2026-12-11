"""BEHANC 6.29.12: photographic TOP 10 reputation board, original Ville artwork.

Read-only UI for /reps; same per-chat scores and 12-hour decay from REP101.
No modifications to points, daily-vote limits, promotions, or admin rights.
"""
from __future__ import annotations

import asyncio
from io import BytesIO
import logging
from pathlib import Path
import re
import time
import unicodedata

from telegram import InputFile
from telegram.error import RetryAfter, BadRequest, Forbidden
from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler, filters
from .store import Store

LOG = logging.getLogger('behanc.reps111')
NAME_LIMIT = 100
ROWS = (329, 450, 571, 694, 816, 938, 1059, 1173, 1288, 1402)
HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / 'reps111_template.jpg'
CROWN = HERE / 'reps111_crown.png'


def _clean(text: str | None) -> str:
    value = unicodedata.normalize('NFC', str(text or ''))
    value = ''.join(' ' if unicodedata.category(c) in ('Cc','Cf','Zl','Zp') else c for c in value)
    return ' '.join(value.split())[:NAME_LIMIT]


def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    paths = (
        ('/usr/share/fonts/opentype/inter/Inter-Bold.otf',
         '/usr/share/fonts/opentype/inter/Inter-Medium.otf'),
        ('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
         '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'),
        ('/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf',
         '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf'),
        ('/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
         '/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf'),
    )
    for pair in paths:
        p = Path(pair[0] if bold else pair[1])
        if p.is_file():
            return ImageFont.truetype(str(p), size)
    for key in ('DejaVuSans-Bold.ttf','DejaVuSans.ttf'):
        try: return ImageFont.truetype(key, size)
        except OSError: continue
    try: return ImageFont.load_default(size=size)
    except TypeError: return ImageFont.load_default()


def _ellipsize(draw, text: str, font, width: float) -> str:
    if draw.textlength(text, font=font) <= width:return text
    suffix='…'
    lo, hi=0,len(text)
    while lo<hi:
        mid=(lo+hi+1)//2
        if draw.textlength(text[:mid].rstrip()+suffix,font=font)<=width:lo=mid
        else:hi=mid-1
    return text[:lo].rstrip()+suffix if lo else suffix


def render(rows: list[dict]) -> bytes:
    """Draw dynamic values over a sanitized copy of the user's exact photo.

    The supplied backdrop retains all rows, borders, highlights, ranks and the Ville
    header. Only original names, handles and score digits were removed from it.
    """
    from PIL import Image, ImageDraw
    with Image.open(TEMPLATE) as img:
        image=img.convert('RGB').copy()
    if image.size!=(1468,1536):
        raise ValueError('Ville reference image dimensions changed')
    draw=ImageDraw.Draw(image)
    crown=None
    if CROWN.is_file():
        with Image.open(CROWN) as cr:crown=cr.convert('RGBA').copy()
    for i,cy in enumerate(ROWS):
        row=rows[i] if i<len(rows) else None
        name=_clean(row.get('name')) if row else ''
        username=_clean(row.get('username')) if row else ''
        points=max(0,int(row.get('points',0))) if row else None
        if not row:
            continue
        name=name or ('User '+str(row['user']))
        if username.startswith('@'): username=username[1:]
        if not re.fullmatch(r'[A-Za-z0-9_]{5,32}',username):username=''
        handle=f'(@{username})' if username else ''
        crown_w=(crown.width+12) if i==0 and crown else 0
        username_font=_font(30,False)
        username_width=draw.textlength(handle,font=username_font) if handle else 0
        gap=18 if handle else 0
        font=_font(37,True)
        allotted=max(195,1090-237-username_width-gap-crown_w)
        for size in (37,35,33,31,29,27,25):
            font=_font(size,True)
            if draw.textlength(name,font=font)<=allotted:break
        name=_ellipsize(draw,name,font,allotted)
        draw.text((237,cy),name,fill=(254,254,254),font=font,anchor='lm')
        nx=237+draw.textlength(name,font=font)+12
        if i==0 and crown:
            image.paste(crown,(int(nx),int(cy-crown.height/2)),crown)
            nx+=crown.width+8
        if handle:
            draw.text((nx,cy+1),handle,fill=(175,175,175),font=username_font,anchor='lm')
        score=str(points)
        score_font=_font(39 if len(score)<4 else 32,True)
        draw.text((1400,cy),score,fill=(255,255,255),font=score_font,anchor='rm')
    stream=BytesIO()
    image.save(stream,format='JPEG',quality=94,subsampling=0,optimize=True)
    return stream.getvalue()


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
                await msg.reply_text('No reputation points yet.',do_quote=False)
                raise ApplicationHandlerStop
            await asyncio.gather(*(self._refresh(chat.id,row) for row in rows))
            jpg=await asyncio.to_thread(render,rows)
            photo=InputFile(BytesIO(jpg),filename='Ville_reputation.jpg')
            await self.bot.send_photo(chat_id=chat.id,photo=photo)
        except ApplicationHandlerStop:raise
        except Exception:
            LOG.exception('REPS leaderboard render failed')
            try:await msg.reply_text('Reputation ranking temporarily unavailable.',do_quote=False)
            except Exception:pass
        raise ApplicationHandlerStop

    async def bare(self,update,context):
        msg=getattr(update,'message',None)
        if not msg or getattr(update,'edited_message',None) or getattr(msg,'via_bot',None) or getattr(msg,'forward_origin',None):
            return
        if str(getattr(msg,'text','')).strip().lower()!='reps':return
        import os
        if os.getenv('BEHANC_PLAIN_COMMANDS','1').strip().lower() in ('0','off','false'):return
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
