"""Hard ingress firewall and transport-level ban/reply safeguards.

Never creates a second polling instance, writes to the DB, modifies grants, or
retries Telegram sends. A non-prefixed text is stopped before all bot handlers.
This is a deliberately strict policy: passive text observers do not see it.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import json
import logging
from pathlib import Path

from .policy import (BAN_TRANSPORT, GENERATORS, TRANSPORT_REPLY,
                     MessageLedger, command_name, is_privileged_for_ban)

LOG=logging.getLogger('behanc.guard49')
CURRENT=contextvars.ContextVar('behanc_security49',default=None)


def _as_int(v):
    try: return int(v)
    except (TypeError, ValueError): return None


def _get_reply_id(data):
    value=data.get('reply_parameters')
    if isinstance(value,str):
        try:value=json.loads(value)
        except (ValueError,TypeError):value=None
    if isinstance(value,dict):return _as_int(value.get('message_id'))
    if value is not None:return _as_int(getattr(value,'message_id',None))
    return _as_int(data.get('reply_to_message_id'))


def _set_reply(data,target):
    """Replace only target; preserve other reply semantics when possible."""
    from telegram import ReplyParameters
    payload=data.get('reply_parameters')
    if isinstance(payload,str):
        try:payload=json.loads(payload)
        except (ValueError,TypeError):payload={}
    if hasattr(payload,'to_dict'):
        payload=payload.to_dict()
    if not isinstance(payload,dict):payload={}
    payload={k:v for k,v in payload.items() if k in ('chat_id','quote','quote_parse_mode','quote_entities','quote_position')}
    payload['message_id']=target
    payload['allow_sending_without_reply']=True
    data['reply_parameters']=ReplyParameters(**payload)
    data.pop('reply_to_message_id',None)


class Security:
    def __init__(self, upgrade):
        self.upgrade=upgrade
        self.r=upgrade.r
        self.app=self.r.app
        self.bot=self.r.bot
        self.service=self.r.s
        self.ledger=MessageLedger()
        self.ingress_handler=None
        self.transport=None
        self.original_close=None
        self.owner_id=_as_int(getattr(self.r,'owner',None))
        self.root=Path(self.service.config.data_dir).parent
        self.acl_path=self.root/'data'/'behanc_ban_acl.json'
        self._acl_cache=None
        self._acl_stat=None
        self.blocked_ban=0
        self.blocked_plain=0

    async def gate(self, update, context):
        """Earliest handler: hard stop for every text without explicit / or ."""
        from telegram.ext import ApplicationHandlerStop
        message=getattr(update,'effective_message',None)
        if message is None or getattr(update,'callback_query',None):
            # Callback actions are not commands; cannot inherit an earlier actor.
            CURRENT.set(None)
            return
        name=command_name(getattr(message,'text',None) or getattr(message,'caption',None))
        self.ledger.incoming(message,name)
        actor=getattr(getattr(update,'effective_user',None),'id',None)
        chat=getattr(message,'chat_id',None)
        msg_id=getattr(message,'message_id',None)
        CURRENT.set((chat,actor,name,msg_id,getattr(message,'message_thread_id',None)) if name else None)
        if (getattr(message,'text',None) is not None or getattr(message,'caption',None) is not None) and not name:
            self.blocked_plain+=1
            raise ApplicationHandlerStop

    def _allowlisted(self,chat,actor):
        """Optional explicit grants, separate from mute, scoped by group and ID.
        File absence or invalid content means deny. No in-bot command changes it.
        """
        if self.acl_path.is_symlink():return False
        try:
            stat=self.acl_path.stat()
            state=(stat.st_mtime_ns,stat.st_size)
            if state != self._acl_stat:
                if stat.st_size > 32768:return False
                obj=json.loads(self.acl_path.read_text('utf8'))
                if not isinstance(obj,dict):return False
                self._acl_cache=obj
                self._acl_stat=state
            grants=self._acl_cache.get(str(chat),[]) if isinstance(self._acl_cache,dict) else []
            return isinstance(grants,list) and len(grants) <= 100 and actor in grants
        except (OSError,UnicodeError,ValueError,TypeError):return False

    async def _authorized_ban(self, chat, actor, command, target):
        if not isinstance(chat,int) or chat>=0 or actor is None or target is None:
            return False
        if target in {actor,self.owner_id,getattr(self.bot,'id',None)}:
            return False
        # Telegram must confirm current actor role. Unknown status => deny.
        try:
            me=await asyncio.wait_for(self.bot.get_chat_member(chat,actor),timeout=7)
            status=str(getattr(me,'status','')).lower()
            role='creator' if status in ('creator','owner') else ('administrator' if status=='administrator' else 'member')
            listed=self._allowlisted(chat,actor)
            if not is_privileged_for_ban(command,actor,self.owner_id,role,listed):return False
            victim=await asyncio.wait_for(self.bot.get_chat_member(chat,target),timeout=7)
            if str(getattr(victim,'status','')).lower() in ('creator','owner','administrator'):
                return False
            return True
        except (asyncio.CancelledError,KeyboardInterrupt):raise
        except Exception:
            return False

    def install_transport(self):
        cls=type(self.bot)
        original=cls._do_post
        if not {'endpoint','data'}.issubset(inspect.signature(original).parameters):
            raise RuntimeError('transport_shape_unknown')
        security=self
        @functools.wraps(original)
        async def post(bot,endpoint,data,*args,**kwargs):
            if bot is not security.bot:
                return await original(bot,endpoint,data,*args,**kwargs)
            if endpoint not in BAN_TRANSPORT and endpoint not in TRANSPORT_REPLY:
                return await original(bot,endpoint,data,*args,**kwargs)
            if not isinstance(data,dict):
                if endpoint in BAN_TRANSPORT:raise PermissionError('ban_request_shape_unknown')
                return await original(bot,endpoint,data,*args,**kwargs)
            # Correct a known old /help caption advertising unsafe bare commands.
            if endpoint == 'sendMessage' and isinstance(data.get('text'),str):
                old_help='commands accept a slash or the plain lowercase form.'
                if old_help in data['text']:
                    data=dict(data)
                    data['text']=(data['text'].replace(old_help,'commands require / or . before the name.')
                                  .replace('use help ','use /help '))
            info=CURRENT.get()
            chat=_as_int(data.get('chat_id'))
            if endpoint in BAN_TRANSPORT:
                actor=info[1] if info and info[0]==chat else None
                name=info[2] if info and info[0]==chat else None
                target=_as_int(data.get('user_id'))
                if not await security._authorized_ban(chat,actor,name,target):
                    security.blocked_ban+=1
                    LOG.warning('BAN_DENIED chat=%s actor=%s endpoint=%s',chat,actor,endpoint)
                    raise PermissionError('BEHANC: ban permission denied; mute does not imply ban')
                return await original(bot,endpoint,data,*args,**kwargs)
            # Only generation replies are redirected. Never touch other replies,
            # menus, cover previews, or moderation output.
            current=_get_reply_id(data)
            thread=data.get('message_thread_id')
            key=None
            if chat is not None and current is not None and security.ledger.command(chat,current) in GENERATORS:
                key=current
            elif info and info[0]==chat and info[2] in GENERATORS and current is None:
                key=info[3]
            if key is None:
                return await original(bot,endpoint,data,*args,**kwargs)
            target=security.ledger.reply_target(chat,key,thread)
            updated=dict(data)
            if target is not None and target != current:
                _set_reply(updated,target)
            elif target is None and current==key:
                updated.pop('reply_parameters',None)
                updated.pop('reply_to_message_id',None)
            return await original(bot,endpoint,updated,*args,**kwargs)
        cls._do_post=post
        self.transport=(cls,original,post)

    def remove(self):
        if self.ingress_handler:
            self.app.remove_handler(self.ingress_handler,group=-10_000_000)
            self.ingress_handler=None
        if self.transport:
            cls,original,wrapped=self.transport
            if cls._do_post is wrapped:cls._do_post=original
            self.transport=None


def install(upgrade):
    """Install only in the v6.28.64 integration, after other runtime guards."""
    from telegram import Update
    from telegram.ext import TypeHandler
    if getattr(upgrade,'guard49',None):return upgrade.guard49
    obj=Security(upgrade)
    # First validate transport, then attach the admission firewall.
    obj.install_transport()
    try:
        handler=TypeHandler(Update,obj.gate,block=True)
        obj.app.add_handler(handler,group=-10_000_000)
        obj.ingress_handler=handler
        original_close=upgrade.close
        @functools.wraps(original_close)
        async def close_guard(*args,**kwargs):
            obj.remove()
            return await original_close(*args,**kwargs)
        upgrade.close=close_guard
        obj.original_close=original_close
        upgrade.guard49=obj
        LOG.warning('BEHANC security49 installed strict_plain_text=1 ban_acl_separate=1 last_reply=1')
    except BaseException:
        obj.remove()
        raise
    return obj
