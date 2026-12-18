"""Bounded, group-scoped operational commands; no administrative mutations."""
from __future__ import annotations
import asyncio
import io
import time
from .incident_core_v62842 import GROUP

async def report(service):
    from .count_evidence_v62842 import audit
    from .gc.store import day_for
    async with service.gc.db.lock:
        return await audit(service.gc.db.conn,GROUP,day_for(time.time()))

def render_health(data):
    """Admin health card (bot.ui.renders.integrity)."""
    from .ui.renders import integrity
    return integrity(data)

def register(service,app):
    from telegram.ext import CommandHandler,ApplicationHandlerStop,filters
    last={};render_gate=asyncio.Semaphore(1)
    async def integrity(update,context):
        chat=update.effective_chat;user=update.effective_user
        if not chat or chat.id!=GROUP or not user:return
        member=await context.bot.get_chat_member(GROUP,user.id)
        if member.status not in ('creator','administrator'):raise ApplicationHandlerStop
        if time.monotonic()-last.get(('health',GROUP),-1e9)<60:raise ApplicationHandlerStop
        last[('health',GROUP)]=time.monotonic()
        async with render_gate:
            data=await report(service);raw=await asyncio.to_thread(render_health,data)
        buf=io.BytesIO(raw);buf.name='integrity.jpg'
        await context.bot.send_photo(chat_id=GROUP,photo=buf,read_timeout=30,write_timeout=45)
        raise ApplicationHandlerStop
    async def countcheck(update,context):
        chat=update.effective_chat;user=update.effective_user
        if not chat or chat.id!=GROUP or not user:return
        if time.monotonic()-last.get(('count',user.id),-1e9)<10:raise ApplicationHandlerStop
        if time.monotonic()-last.get(('count_group',GROUP),-1e9)<5:raise ApplicationHandlerStop
        last[('count',user.id)]=time.monotonic()
        last[('count_group',GROUP)]=time.monotonic()
        if len(last)>256:
            now=time.monotonic()
            for k in list(last):
                if now-last[k]>60:last.pop(k,None)
        target=await service.activity_v6265._user(update,context,command='countcheck')
        if target:
            from .gc.store import day_for
            from .activity_v6265.runtime import goal_for
            from .actv_glass_v62843.renderer import metrics
            uid,_,_=target;day=day_for(time.time())
            stats=await service.gc.db.user_snapshot(GROUP,uid,day=day)
            today=int(stats['today']);goal=goal_for(GROUP);pct,left,cycle,within=metrics(today,goal)
            text=(f'Activity check · {day}\n'
                  f'User ID: {uid}\n'
                  f'Observed today: {today} · All-time recorded: {stats["total"]}\n'
                  f'Completed cycles: {today//goal} · Cycle size: {goal}\n'
                  f'Current cycle {cycle}: {within}/{goal} · Remaining: {left}\n'
                  'Source: this group’s GC database. Historic baseline retained; unseen messages cannot be reconstructed.')
            await context.bot.send_message(chat_id=GROUP,text=text,parse_mode=None)
        raise ApplicationHandlerStop
    scope=filters.Chat(chat_id=GROUP)
    app.add_handler(CommandHandler('integrity',integrity,filters=scope),group=-98)
    app.add_handler(CommandHandler('countcheck',countcheck,filters=scope),group=-98)
    from . import handlers
    for target,row in [(handlers.ADMIN,('integrity','Inspect read-only group integrity')),(handlers.COMMON,('countcheck','Check observed message activity'))]:
        if not any(x[0]==row[0] for x in target):target.append(row)
