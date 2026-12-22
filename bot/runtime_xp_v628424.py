"""Targeted delivery compatibility, early XP observation and responsive outbox.

No history reconstruction, no rule/formula changes, no replay of Telegram sends.
"""
from __future__ import annotations
import asyncio
import functools
import inspect
import logging
import sqlite3
import time

LOG=logging.getLogger('media_guard.runtime424')

async def delegate_compatible(function,owner,*args,**kwargs):
    signature=inspect.signature(function)
    parameters=signature.parameters
    positional=[p for p in parameters.values() if p.kind in (p.POSITIONAL_ONLY,p.POSITIONAL_OR_KEYWORD)]
    args=tuple(args)
    bound=getattr(function,'__self__',None) is not None
    if bound or (positional and positional[0].name in {'chat_id','cid','chat'}):
        if args and args[0] is owner:args=args[1:]
    elif positional and positional[0].name in {'self','owner'}:
        if (not args or args[0] is not owner) and positional[0].name not in kwargs:args=(owner,*args)
    accepts_kwargs=any(p.kind==p.VAR_KEYWORD for p in parameters.values())
    if not accepts_kwargs and 'difficulty' not in parameters and kwargs.get('difficulty','absent') is None:
        kwargs.pop('difficulty')
    signature.bind(*args,**kwargs)
    # An internal TypeError must propagate: never call a publisher twice.
    return await function(*args,**kwargs)

def retry_xp(function):
    @functools.wraps(function)
    async def wrapped(*args,**kwargs):
        for attempt in range(3):
            try:return await function(*args,**kwargs)
            except sqlite3.OperationalError as error:
                code=getattr(error,'sqlite_errorcode',0) or 0
                if (code&255) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED) or attempt==2:raise
                # The audited accept method rolls back failures after BEGIN;
                # a failed BEGIN has made no changes. Preserve its durable dedup.
                await asyncio.sleep(.05*(attempt+1))
    return wrapped

async def publish_compatible(function,owner,chat_id,kind,*,scheduled=False,difficulty=None):
    # Bind BEFORE invoking. Catching a TypeError from an awaited send and calling
    # again would risk duplicate publications after partial side effects.
    signature=inspect.signature(function)
    parameters=signature.parameters
    bound=getattr(function,'__self__',None) is not None
    args=(chat_id,kind) if bound else (owner,chat_id,kind)
    kwargs={'scheduled':scheduled,'difficulty':difficulty}
    accepts_kwargs=any(p.kind==p.VAR_KEYWORD for p in parameters.values())
    if not accepts_kwargs and 'difficulty' not in parameters and difficulty is None:
        kwargs.pop('difficulty')
    signature.bind(*args,**kwargs)
    return await function(*args,**kwargs)

async def current_daily(service,chat_id,user_id):
    from .gc.store import day_for
    store=service.gc.db
    if store.conn is None:return 0,False
    day=day_for(time.time())
    async with store.lock:
        async with store.conn.execute(
            'SELECT messages FROM gc_daily WHERE chat_id=? AND user_id=? AND day=?',
            (int(chat_id),int(user_id),day)) as cursor:
            row=await cursor.fetchone()
    return int(row[0]) if row else 0,True

async def activity_photos(service,uid,cid,budget=16):
    from .profile_photos_v62842 import photo_for_bot,user_photo
    tasks=[asyncio.create_task(user_photo(service,uid)),
           asyncio.create_task(photo_for_bot(service.bot,cid,is_group=True))]
    try:
        done,_=await asyncio.wait(tasks,timeout=budget)
        return tuple(t.result() if t in done and not t.cancelled() and t.exception() is None else None for t in tasks)
    finally:
        for task in tasks:
            if not task.done():task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)

async def run_outbox(scheduler):
    from .xp.levelup_runtime_v6279 import notify_level_up
    controller=scheduler.controller
    wake=getattr(scheduler,'wake424',None)
    if wake is None:wake=scheduler.wake424=asyncio.Event()
    pending=set()
    async def send(row):
        try:await notify_level_up(controller,row)
        except asyncio.CancelledError:raise
        except Exception:
            LOG.exception('XP notification failed; claimed state retained for review')
        finally:wake.set()
    try:
        while True:
            wake.clear()
            # Claims never exceed the number of available delivery slots.
            pending={task for task in pending if not task.done()}
            slots=2-len(pending)
            if slots:
                try:rows=await controller.db.due_notifications(limit=slots)
                except asyncio.CancelledError:raise
                except Exception:
                    LOG.exception('XP outbox read failed')
                    rows=[]
                for row in rows:
                    pending.add(asyncio.create_task(send(row),name='be424-xp-delivery'))
            try:await asyncio.wait_for(wake.wait(),timeout=5)
            except TimeoutError:pass
    finally:
        for task in pending:task.cancel()
        await asyncio.gather(*pending,return_exceptions=True)

def install(service,app):
    if getattr(service,'_runtime424',False):return
    from telegram.ext import MessageHandler,filters
    from .incident_core_v62842 import GROUP
    xp=service.xp
    found=[]
    for group,handlers in list(app.handlers.items()):
        for handler in list(handlers):
            callback=inspect.unwrap(getattr(handler,'callback',lambda:None))
            if getattr(callback,'__self__',None) is xp and getattr(callback,'__name__','')=='track':
                found.append((handler,group))
    if not found:raise RuntimeError('XP observer not found; runtime424 stopped')
    for handler,group in found:app.remove_handler(handler,group)
    original_track=xp.track
    async def observe(update,context):
        message=getattr(update,'message',None)
        if message is None or getattr(getattr(message,'chat',None),'id',None)!=GROUP:return
        await original_track(update,context)
    priority=min([0,*app.handlers])-1
    app.add_handler(MessageHandler(filters.Chat(chat_id=GROUP)&filters.ChatType.GROUPS&
                                  filters.UpdateType.MESSAGE&~filters.COMMAND,observe),group=priority)
    scheduler=xp.scheduler
    scheduler.wake424=asyncio.Event()
    original_accept=xp.db.accept
    @functools.wraps(original_accept)
    async def accepted(*args,**kwargs):
        result=await original_accept(*args,**kwargs)
        if result and result.get('accepted') and result.get('levels'):scheduler.wake424.set()
        return result
    xp.db.accept=accepted
    service._runtime424=True
    LOG.info('BE424 XP observer and outbox wake installed; historical counters preserved')
