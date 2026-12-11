"""Bounded RPC on NativeEngine.client. This module NEVER creates a client/session."""
from __future__ import annotations
import asyncio
import inspect
import json
import time
from types import MethodType
from .policy import snapshot


def status_name(value):
    return str(getattr(value,'value',value)).lower()


class NoAutoSleep:
    """Per-call facade: surface FloodWait without modifying the shared client.

    Pyrogram's get_chat_history hardcodes sleep_threshold=60. Rebinding only
    these high-level Python methods makes their invokes use threshold 0.
    """
    METHODS=frozenset(('get_chat_history','get_chat_member','get_messages','delete_messages','resolve_peer'))

    def __init__(self, client):self.client=client

    def __getattr__(self, name):
        value=getattr(self.client,name)
        if name in self.METHODS and inspect.ismethod(value):
            return MethodType(value.__func__,self)
        return value

    async def invoke(self, *args, **kwargs):
        kwargs['sleep_threshold']=0
        return await self.client.invoke(*args,**kwargs)


async def rights(client, chat):
    member=await client.get_chat_member(chat,'me')
    state=status_name(member.status)
    privileges=getattr(member,'privileges',None)
    allowed=state in ('owner','creator') or (state=='administrator' and bool(getattr(privileges,'can_delete_messages',False)))
    return dict(account_id=int(client.me.id),can_delete=allowed,status=state)


async def dispatch(engine, request):
    """Return moderation errors as values; do not poison voice restart budgets."""
    cid=int(request.get('chat_id') or 0)
    if cid != engine.cfg.chat_id or cid>=0:
        return dict(ok=False,error='ForeignChat',retry_after=0)
    now=time.monotonic()
    until=getattr(engine,'_sentinel_flood_until',0)
    if now<until:
        return dict(ok=False,error='FloodWait',retry_after=int(until-now)+1)
    try:
        async with asyncio.timeout(8):
            return dict(ok=True,**await perform(NoAutoSleep(engine.client),cid,request))
    except Exception as exc:
        delay=0
        if 'flood' in type(exc).__name__.lower():
            delay=max(1,int(getattr(exc,'value',0) or getattr(exc,'seconds',0) or 60))+1
            engine._sentinel_flood_until=time.monotonic()+delay
        return dict(ok=False,error=type(exc).__name__,retry_after=delay)


async def perform(client, cid, request):
    op=request['op']
    if op=='be51_probe':
        return await rights(client,cid)
    if op=='be51_history':
        cursor=request.get('cursor',0)
        if type(cursor) is not int or cursor<0: raise ValueError('Invalid cursor')
        items=[];budget=0
        async for message in client.get_chat_history(cid,limit=40,offset_id=cursor):
            if getattr(message,'empty',False):continue
            item=snapshot(message)
            size=len(json.dumps(item,ensure_ascii=True))
            if size>43000:
                item.update(text=item['text'][:1500],links=[v[:512] for v in item['links'][:4]],truncated=True)
                size=len(json.dumps(item,ensure_ascii=True))
            if items and budget+size>45000:break
            items.append(item);budget+=size
        # Returning an empty page is the only completion signal. Short pages
        # can exist for sparse/filtered Telegram histories.
        return dict(items=items,cursor=min((m['mid'] for m in items),default=cursor),complete=not items)
    if op=='be51_delete':
        mid=request.get('mid')
        if type(mid) is not int or mid<=0: raise ValueError('Invalid message ID')
        if not (await rights(client,cid))['can_delete']:
            return dict(result='forbidden')
        message=await client.get_messages(cid,mid)
        if not message or getattr(message,'empty',False): return dict(result='missing')
        item=snapshot(message)
        if item['pinned'] or item['service']: return dict(result='protected')
        expected=request.get('digest')
        if expected and item['digest']!=expected: return dict(result='changed',item=item)
        if request.get('mode')=='all':
            keep=request.get('keep',200)
            age=request.get('age',86400)
            if type(keep) is not int or not 100<=keep<=1000 or type(age) is not int or age<86400:
                raise ValueError('Unsafe retention')
            recent=[]
            async for msg in client.get_chat_history(cid,limit=keep):
                if not getattr(msg,'empty',False): recent.append(msg.id)
            if len(recent)<keep or mid in recent or time.time()-item['ts']<age:
                return dict(result='protected')
        elif request.get('mode')!='spam':
            raise ValueError('Unknown deletion mode')
        result=await client.delete_messages(cid,[mid],revoke=True)
        # Pyrogram returns affected count; a zero is not proof of deletion.
        return dict(result='deleted' if result else 'missing')
    raise ValueError('Unknown Sentinel operation')
