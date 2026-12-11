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
    from PIL import Image,ImageDraw,ImageFont,ImageFilter
    def font(size,bold=False):
        stem='DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'
        try:return ImageFont.truetype('/usr/share/fonts/truetype/dejavu/'+stem,size)
        except OSError:return ImageFont.load_default()
    im=Image.new('RGB',(1200,720),(10,12,17))
    glow=Image.new('RGB',im.size,(0,0,0));g=ImageDraw.Draw(glow)
    g.ellipse((490,260,1310,1090),fill=(26,44,72));glow=glow.filter(ImageFilter.GaussianBlur(100))
    from PIL import ImageChops
    im=ImageChops.add(im,glow);d=ImageDraw.Draw(im,'RGBA')
    d.rounded_rectangle((34,32,1166,688),radius=44,fill=(23,27,35,160),outline=(221,233,255,35),width=2)
    d.text((79,71),'ville',font=font(21,True),fill=(165,176,197))
    d.text((78,112),'Group integrity',font=font(54,True),fill=(244,247,255))
    good=data['aggregate_match'] and data['incremental_match']
    color=(103,231,177) if good else (255,195,104)
    d.ellipse((81,201,95,215),fill=color)
    d.text((108,190),'Checks aligned' if good else 'Review required',font=font(24),fill=color)
    for (x,y,label,value) in [(80,271,'Observed messages',str(data['seen'])),(640,271,'Recorded today',str(data['today'])),
                            (80,416,'New evidenced events',str(data['evidenced'])),(640,416,'Counter drift',str(data['user_drift']+data['daily_drift']+data['missing_seen']+abs(data['seen_drift'])+abs(data['group_drift'])))]:
        d.rounded_rectangle((x-2,y-2,x+476,y+125),radius=24,fill=(230,240,255,7),outline=(230,240,255,15))
        d.text((x+21,y+15),label,font=font(20),fill=(150,163,186))
        d.text((x+18,y+49),value,font=font(43,True),fill=(240,244,252))
    d.text((81,591),'Historic baseline retained · Historic accuracy unverified',font=font(21),fill=(155,166,187))
    d.text((81,628),'Read-only checks · America/Bahia · No counter reset',font=font(18),fill=(119,134,158))
    out=io.BytesIO();im.save(out,'JPEG',quality=91,subsampling=0)
    return out.getvalue()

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
        buf=io.BytesIO(raw);buf.name='ville_integrity.jpg'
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
            from .activity_v6265.render import metrics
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
