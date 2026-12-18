"""Preserve live XP formula and GC cumulative top-three; no database writes."""
from __future__ import annotations
import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import importlib
import io,logging,time
from .top10 import render as render_w
from .top3 import render as render_d

LOG=logging.getLogger('media_guard.rank44')
EXECUTOR=ThreadPoolExecutor(max_workers=1,thread_name_prefix='rank44')
MONTHS=('January','February','March','April','May','June','July','August','September','October','November','December')

def date_label(day):
    current=date.fromisoformat(day)
    return f'{MONTHS[current.month-1]} {current.day}, {current.year}'

def prepare_xp(rows,engine):
    result=[];seen=set()
    for record in sorted((dict(r) for r in rows),key=lambda r:(-int(r['xp']),-int(r['messages']),int(r['user_id']))):
        uid=int(record['user_id'])
        if uid in seen:continue
        if uid<=0 or int(record['xp'])<0 or int(record['messages'])<0:raise ValueError('Invalid XP row')
        seen.add(uid);progress=engine.calculate_progress(int(record['messages']))
        level=int(record.get('level',progress['level']));xp=int(record['xp'])
        if level==int(progress['level']) and 'xp_start' in progress and 'xp_next' in progress:
            start=int(progress['xp_start']);end=progress['xp_next']
            end=int(end) if end is not None else None
        else:
            start=engine.calculate_required_xp(level)
            try:end=engine.calculate_required_xp(level+1)
            except ValueError:end=None
        cap=getattr(engine,'MAX_LEVEL',None)
        maximum=bool(progress.get('is_max') or progress.get('maximum') or
            (isinstance(cap,int) and cap>0 and level>=cap) or (end is not None and end==start))
        if maximum:end=None
        ratio=1. if maximum else max(0.,min(1.,(xp-start)/(end-start))) if end is not None and end>start else None
        record.update(user_id=uid,xp=xp,level=level,xp_start=start,xp_next=end,fill_ratio=ratio,maximum=maximum)
        result.append(record)
        if len(result)==10:break
    return result

async def gc_rows(controller,cid):
    store=controller.service.gc.db
    if store.conn is None:raise RuntimeError('GC store unavailable')
    async with store.lock:
        async with store.conn.execute('SELECT user_id,name,username,messages FROM gc_users '
            'WHERE chat_id=? AND messages>0 ORDER BY messages DESC,user_id ASC LIMIT 3',(int(cid),)) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

async def enrich(controller,rows,bot,cid,budget=6):
    cache=getattr(controller,'_rank44_members',None)
    if cache is None:cache=controller._rank44_members=OrderedDict()
    photos={};result=[dict(row) for row in rows];now=time.monotonic();gate=asyncio.Semaphore(3);photo_gate=asyncio.Semaphore(4)
    async def identity(row):
        uid=int(row['user_id']);key=(uid,row.get('name'),row.get('username'));cached=cache.get(uid)
        if cached and cached[0]>now and cached[1]==key:
            row.update(name=cached[2],username=cached[3]);return
        try:
            async with gate:member=await asyncio.wait_for(bot.get_chat_member(cid,uid),timeout=2)
            user=member.user
            if int(user.id)!=uid:return
            cache[uid]=(time.monotonic()+120,key,user.full_name,user.username)
            cache.move_to_end(uid)
            while len(cache)>128:cache.popitem(last=False)
            row.update(name=user.full_name,username=user.username)
        except asyncio.CancelledError:raise
        except Exception:pass
    async def photo(row):
        # BEHANC_OPTIMIZER_62948: real profile photo, with bounded Bot API backup.
        uid=int(row['user_id'])
        try:
            async with photo_gate:
                value=await asyncio.wait_for(controller.avatar(uid),timeout=2.8)
                if not isinstance(value,(bytes,bytearray)) or not value or len(value)>1_500_000 or not (
                        value.startswith(bytes.fromhex('ffd8ff')) or value.startswith(bytes.fromhex('89504e470d0a1a0a')) or
                        (len(value)>12 and value[:4]==b'RIFF' and value[8:12]==b'WEBP')):
                    from ..behanc_optimizer_v62948.profile_photo import fallback
                    value=await fallback(bot,uid)
                photos[uid]=value
        except asyncio.CancelledError:raise
        except Exception:photos[uid]=None
    tasks=[asyncio.create_task(fn(row)) for row in result for fn in (identity,photo)]
    try:
        if tasks:await asyncio.wait(tasks,timeout=budget)
    finally:
        for task in tasks:
            if not task.done():task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    return result,photos

async def send(bot,chat,msg,raw,filename):
    options={'chat_id':chat.id,'filename':filename,'connect_timeout':10,'read_timeout':45,'write_timeout':70,'pool_timeout':10}
    if getattr(msg,'message_thread_id',None) is not None:options['message_thread_id']=msg.message_thread_id
    with io.BytesIO(raw) as image:
        image.name=filename
        return await bot.send_photo(photo=image,**options)

async def notice(bot,chat,msg,text):
    options={'chat_id':chat.id,'text':text}
    if getattr(msg,'message_thread_id',None) is not None:options['message_thread_id']=msg.message_thread_id
    return await bot.send_message(**options)

def allowed(controller,chat,command,seconds):
    table=getattr(controller,'_rank44_cooldowns',None)
    if table is None:table=controller._rank44_cooldowns=OrderedDict()
    key=(command,chat.id);now=time.monotonic()
    if now-table.get(key,-1e10)<seconds:return False
    table[key]=now;table.move_to_end(key)
    while len(table)>64:table.popitem(last=False)
    return True

async def command(controller,update,context,kind):
    chat=update.effective_chat;msg=update.effective_message
    if not msg or not chat or chat.type not in ('group','supergroup'):return
    # Same group isolation as the validated installer; no photo reads elsewhere.
    import os
    configured=os.environ.get('VOICE_CHAT_ID','').strip()
    if configured and int(chat.id)!=int(configured):return
    if not allowed(controller,chat,kind,12 if kind=='w' else 10):return
    gate=getattr(controller,'_rank44_gate',None)
    if gate is None:gate=controller._rank44_gate=asyncio.Semaphore(2)
    started=time.perf_counter()
    try:
        async with gate:
            if kind=='w':
                from ..xp.ranking_manager import get_top_users
                from ..xp import xp_engine
                async with controller.db.lock:records=await get_top_users(controller.db,chat.id,10)
                rows=prepare_xp(records,xp_engine)
            else:rows=await gc_rows(controller,chat.id)
            if not rows:return await notice(context.bot,chat,msg,'No recorded ranking members in this group yet.')
            rows,avatars=await enrich(controller,rows,context.bot,chat.id,budget=6 if kind=='w' else 5)
            loop=asyncio.get_running_loop()
            if kind=='w':
                backdrop=None
                try:
                    from ..xp.w_cover import load_w_cover
                    backdrop=await asyncio.to_thread(load_w_cover,controller.service.config.data_dir,chat.id)
                except Exception:backdrop=None
                raw=await loop.run_in_executor(EXECUTOR,lambda:render_w(rows,avatars,backdrop=backdrop))
                filename='top10.jpg'
            else:
                from ..gc.store import day_for
                label=date_label(day_for(time.time()))
                from ..ultraviolet.runtime import read_banner
                banner=await asyncio.to_thread(read_banner,controller.service.config.data_dir,chat.id)
                raw=await loop.run_in_executor(EXECUTOR,lambda:render_d(rows,avatars,label,backdrop=banner))
                filename='top3.jpg'
        await send(context.bot,chat,msg,raw,filename)
        LOG.info('RANK44 DELIVERED | command=%s elapsed_ms=%.1f',kind,(time.perf_counter()-started)*1000)
    except asyncio.CancelledError:raise
    except Exception:
        # Existing v42 incident capture picks up the structural exception.
        # Never retry a possibly delivered photo after an ambiguous timeout.
        LOG.exception('RANK44 command failed | command=%s',kind)

async def top10(controller,update,context):return await command(controller,update,context,'w')
async def top3(controller,update,context):return await command(controller,update,context,'d')
