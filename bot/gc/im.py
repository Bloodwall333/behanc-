"""Individual group message card; replaces ONLY PTB's existing /im handler."""
from __future__ import annotations
import asyncio
import io
import logging
import re
import time
from telegram.ext import CommandHandler
from telegram.error import BadRequest
from .im_render import render_im
from ..xp.xp_engine import calculate_progress

LOG=logging.getLogger('media_guard.im')
HANDLE=re.compile(r'^@[A-Za-z0-9_]{5,32}$')

class IMController:
    def __init__(self,gc):
        self.gc=gc
        self.service=gc.service
        self._limits={}

    def install(self,app):
        # XP /im remains an old handler unless explicitly removed. We remove
        # ONLY the exact /im command, leaving /xp /rank /profile and XP intact.
        old=[]
        for h in list(app.handlers.get(0, [])):
            if isinstance(h,CommandHandler) and set(h.commands)=={'im'}:
                old.append(h)
        if len(old)!=1:
            raise RuntimeError('expected exactly one existing /im handler in group 0')
        for h in old:app.remove_handler(h,group=0)
        app.add_handler(CommandHandler('im',self.show),group=0)

    async def _reply(self,msg,txt):
        try: await msg.reply_text(txt)
        except BadRequest: pass

    async def show(self,update,context):
        msg=update.effective_message
        chat=update.effective_chat
        if not msg or not chat or chat.type not in ('group','supergroup'):return
        now=time.monotonic()
        # Per member: someone else's /im a second ago is no reason to ignore this one.
        limit_key=(chat.id,getattr(update.effective_user,'id',0))
        if now-self._limits.get(limit_key,-1e10)<3:return
        self._limits[limit_key]=now
        try:
            target=None
            if msg.reply_to_message and msg.reply_to_message.from_user:
                target=msg.reply_to_message.from_user
            elif context.args:
                if len(context.args)!=1 or not HANDLE.fullmatch(context.args[0]):
                    await self._reply(msg,'use /im or reply to a member, or /im @username')
                    return
                uid=await self.gc.db.find_username(chat.id,context.args[0])
                if uid is None:
                    await self._reply(msg,'member not found\n\nreply to their message with /im')
                    return
                class Known:pass
                target=Known()
                target.id=uid;target.full_name='member';target.username=context.args[0][1:]
            else:
                target=update.effective_user
            if target is None or getattr(target,'is_bot',False):
                await self._reply(msg,'no member identified\n\nreply to their message with /im')
                return
            uid=int(target.id)
            stats=await self.gc.db.user_snapshot(chat.id,uid)
            if stats.get('total',0)==0:
                # Useful for members with no observed messages: still a true zero.
                stats['name']=getattr(target,'full_name',None) or 'member'
                stats['username']=getattr(target,'username',None)
            name=(getattr(target,'full_name',None) or stats.get('name') or 'member')
            if name=='member' and stats.get('name'):
                name=stats['name']
            username=getattr(target,'username',None) or stats.get('username')
            xp_percent=None
            try:
                if self.service.xp.db.db is not None:
                    xp=await self.service.xp.db.user(chat.id,uid)
                    if xp:
                        xp_percent=calculate_progress(int(xp['messages']))['percent']
            except Exception:
                LOG.warning('XP progress temporarily unavailable for /im')
            # Cards behind the member are the actual neighbors: rank-1 on
            # top, rank+1 at the bottom. NEVER the group's global top two.
            neighbors=stats.get('neighbors',(None,None))
            from ..native_avatar_v62881 import real_name
            async def named(entry):
                entry=dict(entry)
                entry['name'],entry['username']=await real_name(context.bot,chat.id,int(entry['user_id']),entry.get('name'),entry.get('username'))
                return entry
            name,username=await real_name(context.bot,chat.id,uid,name,username)
            neighbors=tuple([await named(e) if e is not None else None for e in neighbors])
            photo_jobs=[self.gc._photo(uid,is_group=False)]
            for entry in neighbors:
                if entry is not None:
                    photo_jobs.append(self.gc._photo(int(entry['user_id']),is_group=False))
            found=iter(await asyncio.gather(*photo_jobs))
            portrait=next(found)
            neighbor_photos=tuple(next(found) if e is not None else None for e in neighbors)
            async with self.gc._render_slots:
                raw=await asyncio.to_thread(render_im,name,username,stats,xp_percent,
                                            portrait,neighbors,neighbor_photos)
            img=io.BytesIO(raw);img.name='individual_messages.jpg'
            try:
                await msg.reply_photo(img,connect_timeout=12,read_timeout=30,write_timeout=40)
            except BadRequest as err:
                if 'message to be replied not found' not in str(err).lower():raise
                img.seek(0)
                await context.bot.send_photo(chat_id=chat.id,photo=img,read_timeout=30,write_timeout=40)
        except Exception as exc:
            LOG.exception('/im render failed | reason=%s',type(exc).__name__)
