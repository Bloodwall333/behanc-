"""Replace only the /actv callback body; resolve targets through existing code."""
from __future__ import annotations
import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import logging
import time
from .renderer import draw_scene

LOG=logging.getLogger('media_guard.actv43')
EXECUTOR=ThreadPoolExecutor(max_workers=1,thread_name_prefix='actv43')

async def daily(service,cid,uid):
    from ..gc.store import day_for
    store=service.gc.db
    if store.conn is None:raise RuntimeError('Activity store unavailable')
    day=day_for(time.time())
    async with store.lock:
        async with store.conn.execute('SELECT messages FROM gc_daily WHERE chat_id=? AND user_id=? AND day=?',
            (int(cid),int(uid),day)) as cursor:row=await cursor.fetchone()
    return int(row[0]) if row else 0

async def photos(controller,uid,cid):
    try:
        from ..profile_photos_v62842 import photo_for_bot
    except ImportError:
        calls=[controller._photo(uid),controller._group_photo(cid,controller.s.bot)]
    else:
        calls=[photo_for_bot(controller.s.bot,uid),photo_for_bot(controller.s.bot,cid,is_group=True)]
    tasks=[asyncio.create_task(call) for call in calls]
    try:
        done,_=await asyncio.wait(tasks,timeout=16)
        return tuple(t.result() if t in done and not t.cancelled() and t.exception() is None else None for t in tasks)
    finally:
        for task in tasks:
            if not task.done():task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)

async def identity(context,cid,target):
    uid,name,username=target
    try:
        member=await asyncio.wait_for(context.bot.get_chat_member(cid,uid),timeout=2.5)
        user=member.user
        if int(user.id)==int(uid):return uid,user.full_name,user.username
    except asyncio.CancelledError:raise
    except Exception:pass
    return target

async def activity(controller,update,context):
    from ..activity_v6265.runtime import goal_for
    msg=update.effective_message;chat=update.effective_chat
    if not msg or not chat or chat.type not in ('supergroup','group'):return
    if not controller._cooldown(('actv',chat.id),5):return
    target=await controller._user(update,context,command='actv')
    if target is None:return
    started=time.perf_counter()
    try:
        gate=getattr(controller,'_actv43_gate',None)
        if gate is None:gate=controller._actv43_gate=asyncio.Semaphore(2)
        async with gate:
            photo_task=asyncio.create_task(photos(controller,target[0],chat.id))
            try:
                uid,name,username=await identity(context,chat.id,target)
                user_photo,group_photo=await photo_task
            finally:
                if not photo_task.done():photo_task.cancel()
                await asyncio.gather(photo_task,return_exceptions=True)
            # Read on the same store/day as the message writer, after photo I/O.
            count=await daily(controller.s,chat.id,uid)
            loop=asyncio.get_running_loop()
            from ..activity_v6265.runtime import cover_file  # /acover: the group's activity logo
            def logo():
                path=cover_file(controller.s.config.data_dir,chat.id)
                try:return path.read_bytes() if path.is_file() and path.stat().st_size<=2_000_000 else None
                except OSError:return None
            group_logo=await asyncio.to_thread(logo)
            def render():return draw_scene(group_name=chat.title or '',total_today=count,target_name=name,
                username=username,avatar=user_photo,group_avatar=group_photo,goal=goal_for(chat.id),logo=group_logo)
            result=await loop.run_in_executor(EXECUTOR,render)
        with io.BytesIO(result) as picture:
            picture.name='activity.jpg'
            options={'chat_id':chat.id,'photo':picture,'filename':picture.name,
                'write_timeout':50,'read_timeout':35,'connect_timeout':10,'pool_timeout':10}
            if getattr(msg,'message_thread_id',None) is not None:options['message_thread_id']=msg.message_thread_id
            await context.bot.send_photo(**options)
        LOG.info('ACTV43 DELIVERED | elapsed_ms=%.1f',(time.perf_counter()-started)*1000)
    except asyncio.CancelledError:raise
    except Exception:
        # v42 captures this structural exception for the existing incident log.
        # No second send after an ambiguous photo delivery outcome.
        LOG.exception('ACTV43 command failed')
