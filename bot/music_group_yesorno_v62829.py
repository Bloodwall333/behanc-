"""Event-driven group Yes/No confirmation for queue stop; never send DMs."""
from __future__ import annotations
import asyncio
from collections import OrderedDict
import logging
import secrets
import time
from telegram import InlineKeyboardButton,InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler

_BG_TASKS=set()
def _keep_task(task):
    # Hold a strong ref so the loop cannot drop the task mid-flight.
    _BG_TASKS.add(task);task.add_done_callback(_BG_TASKS.discard);return task


LOG=logging.getLogger('media_guard.music.yesorno_62829')


def menu(chat_id,nonce):
    """One inline button *per row*, with small callback data."""
    yes=InlineKeyboardButton('yes, end it',callback_data=f'mg29:end:y:{chat_id}:{nonce}')
    no=InlineKeyboardButton('no, keep going',callback_data=f'mg29:end:n:{chat_id}:{nonce}')
    return InlineKeyboardMarkup([[yes],[no]])


class GroupConfirmation:
    def __init__(self,service,app,*,clock=time.monotonic):
        self.s=service
        self.app=app
        self.clock=clock
        self.pending={}
        self.cooldowns={}
        self.guard=asyncio.Lock()

    async def ask(self,chat_id,requester,*,source='manual'):
        """Post in voice group immediately; never in the requester's private DM."""
        if chat_id!=self.s.voice.cfg.chat_id:
            return False
        music=self.s.music
        if not music.current and not music.queue:
            return False
        if source=='participant_left':
            # Do not prompt because an unrelated participant left a call.
            if not music.current or music.current.requester != requester:
                return False
            if music.state not in ('playing','paused','loading'):
                return False
        async with self.guard:
            old=self.pending.get(chat_id)
            if old and old['until']>self.clock():
                return False
            # Ignore repeated raw MTProto left updates for the same session.
            key=(chat_id,requester,source)
            if source=='participant_left' and self.cooldowns.get(key,0)>self.clock():
                return False
            nonce=secrets.token_hex(6)
            self.pending[chat_id]={'nonce':nonce,'actor':requester,
                                   'until':self.clock()+50,'source':source,'message_id':None}
            self.cooldowns[key]=self.clock()+70
        text=('Music · Encerrar fila?\n\nO solicitante saiu da chamada. '
              'Deseja interromper a reprodução e limpar a fila?'
              if source=='participant_left' else
              'Music · Encerrar fila?\n\nDeseja interromper a reprodução e limpar a fila?')
        try:
            # Not replying to a command: group auto-deletion bots cannot break it.
            msg=await self.s.bot.send_message(chat_id,text,reply_markup=menu(chat_id,nonce),
                                              read_timeout=12,write_timeout=12)
            state=self.pending.get(chat_id)
            if state and state['nonce']==nonce:
                state['message_id']=msg.message_id
            _keep_task(asyncio.create_task(self._expire(chat_id,nonce,msg),name='mg29_group_vote_expire'))
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            async with self.guard:
                if self.pending.get(chat_id,{}).get('nonce')==nonce:
                    self.pending.pop(chat_id,None)
            LOG.warning('Could not send group queue prompt: %s',type(exc).__name__)
            return False

    async def _expire(self,chat_id,nonce,msg):
        await asyncio.sleep(50)
        async with self.guard:
            state=self.pending.get(chat_id)
            if not state or state['nonce']!=nonce:
                return
            self.pending.pop(chat_id,None)
        try:
            await msg.edit_text('that confirmation expired\n\nthe queue was kept')
        except Exception:
            pass

    async def on_participant_left(self,user_id):
        try:
            uid=int(user_id)
        except (TypeError,ValueError):
            return
        if uid <= 0:
            return
        await self.ask(self.s.voice.cfg.chat_id,uid,source='participant_left')

    async def callback(self,update,context):
        query=update.callback_query
        if not query or not query.message or not query.from_user:
            return
        import re
        match=re.fullmatch(r'mg29:end:([yn]):(-?\d+):([0-9a-f]{12})',query.data or '')
        if not match:
            return
        choice,cid,nonce=match[1],int(match[2]),match[3]
        if cid!=query.message.chat_id or cid!=self.s.voice.cfg.chat_id or query.message.chat.type not in ('group','supergroup'):
            await query.answer('invalid action',show_alert=True)
            return
        async with self.guard:
            state=self.pending.get(cid)
            valid=bool(state and state['nonce']==nonce and state['until']>=self.clock() and
                       state['message_id']==query.message.message_id)
            actor=state['actor'] if valid else None
        if not valid:
            await query.answer('that confirm expired...',show_alert=True)
            return
        allowed=query.from_user.id==actor
        if not allowed:
            try:
                member=await self.s.bot.get_chat_member(cid,query.from_user.id)
                allowed=member.status in ('administrator','creator','owner')
            except Exception:
                allowed=False
        if not allowed:
            await query.answer('only the requester or an admin can decide',show_alert=True)
            return
        async with self.guard:
            state=self.pending.get(cid)
            if not state or state['nonce']!=nonce:
                await query.answer('already decided')
                return
            self.pending.pop(cid,None)
        await query.answer()
        if choice=='y':
            try:
                await self.s.music.stop()
                text='Music · Reprodução encerrada. Fila limpa.'
            except Exception as exc:
                LOG.warning('Music stop failed: %s',type(exc).__name__)
                text='Music · Não foi possível encerrar. Use /stop novamente.'
        else:
            text='Music · Fila mantida.'
        try:
            await query.edit_message_text(text)
        except Exception:
            pass


def install_parent(service,app):
    """Attach only the music group UI; monitor raw participant events passively."""
    from .voice_process import VoiceProcessDriver
    prompt=GroupConfirmation(service,app)
    service.music_yesorno=prompt
    original=VoiceProcessDriver.__init__
    if not getattr(original,'_mg29_group_yesorno',False):
        def init(self,*args,**kwargs):
            original(self,*args,**kwargs)
            self._mg29_participant_left=prompt.on_participant_left
        init._mg29_group_yesorno=True
        VoiceProcessDriver.__init__=init
    current=getattr(service.voice,'driver',None)
    if isinstance(current,VoiceProcessDriver):
        current._mg29_participant_left=prompt.on_participant_left
    app.add_handler(CallbackQueryHandler(prompt.callback,pattern=r'^mg29:end:[yn]:-?\d+:[0-9a-f]{12}$'))
    return prompt


def install_worker(client,settings,emit):
    """Monitor departure events for configured voice group, without polling or DMs.

    Failure to resolve the call ID leaves this feature disabled, not unscoped.
    The MTProto assistant keeps its existing call transport and decoders.
    """
    from pyrogram.handlers import RawUpdateHandler
    from pyrogram.raw.types import UpdateGroupCallParticipants,PeerUser,InputChannel
    from pyrogram.raw.functions.channels import GetFullChannel
    expected=[None]
    last_attempt=[0.0]
    async def resolve():
        if expected[0] is not None:
            return expected[0]
        now=time.monotonic()
        if now-last_attempt[0]<6:
            return None
        last_attempt[0]=now
        try:
            peer=await asyncio.wait_for(client.resolve_peer(settings.chat_id),timeout=4)
            channel=InputChannel(channel_id=peer.channel_id,access_hash=peer.access_hash)
            result=await asyncio.wait_for(client.invoke(GetFullChannel(channel=channel)),timeout=4)
            call=getattr(getattr(result,'full_chat',None),'call',None)
            expected[0]=getattr(call,'id',None)
        except Exception as exc:
            LOG.debug('Voice call id unavailable for departure observation: %s',type(exc).__name__)
        return expected[0]

    async def on_raw(client_obj,event,users,chats):
        if not isinstance(event,UpdateGroupCallParticipants):
            return
        call_id=await resolve()
        incoming=getattr(getattr(event,'call',None),'id',None)
        if call_id and incoming!=call_id and time.monotonic()-last_attempt[0]>15:
            # Calls can be replaced without restarting the worker. Refresh
            # the call ID, but never accept an unrelated update by default.
            expected[0]=None
            call_id=await resolve()
        if not call_id or incoming!=call_id:
            return
        for participant in event.participants:
            if not getattr(participant,'left',False) or getattr(participant,'is_self',False):
                continue
            peer=getattr(participant,'peer',None)
            if isinstance(peer,PeerUser):
                uid=getattr(peer,'user_id',None)
                if isinstance(uid,int) and uid>0:
                    emit(event='participant_left',user_id=uid)
    client.add_handler(RawUpdateHandler(on_raw),group=3)
