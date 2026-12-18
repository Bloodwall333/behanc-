"""Single-process operational services; no second bot, poller, worker or voice call."""
from __future__ import annotations
import asyncio
from collections import deque,defaultdict
import functools
from datetime import datetime,timezone
import shutil
import json
import logging
import os
from pathlib import Path
import resource
import time
from telegram.ext import CommandHandler, ApplicationHandlerStop
from .report import IncidentReporter, write_atomic
from .maintenance import scan
from .media import inspect_telegram_file

LOG=logging.getLogger('behanc.ops53')


class MasterOps:
    def __init__(self,app,service):
        self.app,self.service=app,service
        self.reporter=IncidentReporter(app,service)
        self.tasks=[];self.closed=False;self.running=False
        self.lags=deque(maxlen=240)
        self.commands=defaultdict(lambda:deque(maxlen=128))
        self.file_task=None
        self.storage=Path(service.config.data_dir)
        self.state_path=self.storage/'ops53'/'temporary_candidates.json'
        self.tmp=self.storage/'ops53'/'inspections'
        self.snapshots={};self.last_clean={'candidates':0,'eligible':0,'removed':0,'bytes_freed':0,'skipped':0}
        self.started=time.monotonic()
        self.disk_free_bytes=None;self.fds=None;self.last_disk_alert=0.
        self.heartbeat=self.storage/'ops53'/'heartbeat.json'
        self._lock=asyncio.Lock()

    async def start(self):
        if self.running:return
        self.running=True
        await self.reporter.start()
        self.tasks=[asyncio.create_task(self.monitor(),name='behanc53_eventloop_monitor'),
                    asyncio.create_task(self.cleanup(),name='behanc53_safe_cleanup')]
        LOG.info('OPS53 online | incident capture, event loop sampler, safe cache sweep')

    async def ready(self):
        await self.reporter.ready()

    async def close(self):
        if self.closed:return
        self.closed=True
        for task in self.tasks:task.cancel()
        if self.tasks:await asyncio.gather(*self.tasks,return_exceptions=True)
        if self.file_task and not self.file_task.done():
            self.file_task.cancel();await asyncio.gather(self.file_task,return_exceptions=True)
        await self.reporter.close()

    async def monitor(self):
        """The one telemetry loop (30 s): loop lag from the shared RuntimeHealth beat, RSS,
        the liveness file, and every hook other modules register in service.telemetry_hooks."""
        period=30.;prev=time.monotonic()
        iteration=0
        try:
            while True:
                await asyncio.sleep(period)
                now=time.monotonic();slept_lag=max(0.,now-prev-period);prev=now
                samples=tuple(getattr(getattr(self.service,'runtime_health',None),'samples',()) or ())
                lag=max(samples[-int(period):],default=slept_lag)
                self.lags.append(lag);iteration+=1
                if lag>2.0:
                    LOG.warning('event_loop_lag=%.3fs | peak_rss=%.1fMiB | tasks=%s',lag,
                                resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,len(asyncio.all_tasks()))
                for hook in tuple(getattr(self.service,'telemetry_hooks',()) or ()):
                    try:hook(lag)
                    except Exception as exc:LOG.debug('telemetry hook failed: %s',type(exc).__name__)
                if iteration%2==0:
                    try:
                        self.disk_free_bytes=await asyncio.to_thread(lambda:shutil.disk_usage(self.storage).free)
                        self.fds=await asyncio.to_thread(lambda:len(tuple(Path('/proc/self/fd').iterdir())))
                        status={'pid':os.getpid(),'observed_utc':datetime.now(timezone.utc).isoformat(timespec='seconds'),
                                'uptime_s':int(now-self.started),'disk_free_bytes':self.disk_free_bytes,
                                'last_lag_ms':round(lag*1000,1),'report_queue':self.reporter.queue.qsize()}
                        await asyncio.to_thread(write_atomic,self.heartbeat,(json.dumps(status)+'\n').encode('utf-8'))
                        if self.disk_free_bytes<512*1024*1024 and now-self.last_disk_alert>3600:
                            self.last_disk_alert=now
                            LOG.warning('Local storage pressure | free_bytes=%s',self.disk_free_bytes)
                    except asyncio.CancelledError:raise
                    except Exception as exc:LOG.error('Heartbeat update failed: %s',type(exc).__name__,exc_info=True)
        except asyncio.CancelledError:raise

    async def sweep(self,delete):
        async with self._lock:
            # Persist the 2-pass metadata. No SQL, cache databases or files are touched.
            def work():
                observed={}
                if self.state_path.is_file() and not self.state_path.is_symlink():
                    try:
                        observed=json.loads(self.state_path.read_text('utf-8'))
                        if not isinstance(observed,dict):observed={}
                    except (ValueError,OSError):observed={}
                result,future=scan(self.storage,observed,delete=delete)
                if delete:
                    write_atomic(self.state_path,(json.dumps(future,sort_keys=True)+'\n').encode())
                return result
            return await asyncio.to_thread(work)

    async def cleanup(self):
        try:
            await asyncio.sleep(1800)
            while True:
                try:
                    self.last_clean=await self.sweep(True)
                    if self.last_clean['removed']:
                        LOG.info('Own stale temporary folders removed=%d bytes=%d',
                                 self.last_clean['removed'],self.last_clean['bytes_freed'])
                except asyncio.CancelledError:raise
                except Exception as exc:
                    LOG.error('Safe maintenance failure: %s',type(exc).__name__,exc_info=True)
                await asyncio.sleep(1800)
        except asyncio.CancelledError:raise

    def pulse(self):
        vals=sorted(self.lags)
        def pct(p):return vals[min(len(vals)-1,int((len(vals)-1)*p))] if vals else None
        r=self.reporter
        # Linux resource high-water is KiB, not the current RSS.
        return {'uptime_seconds':int(time.monotonic()-self.started),
                'lag_p50_ms':round(pct(.5)*1000,1) if vals else None,
                'lag_p95_ms':round(pct(.95)*1000,1) if vals else None,
                'lag_peak_ms':round(vals[-1]*1000,1) if vals else None,
                'tasks':len(asyncio.all_tasks()),'disk_free_bytes':self.disk_free_bytes,
                'open_fds':self.fds,'peak_rss_mib':round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,1),
                'captured':r.captured,'sent':r.sent,'failed_delivery_or_processing':r.failed,
                'queue_depth':r.queue.qsize(),'dropped':r.dropped,'duplicates_suppressed':r.duplicates,
                'last_report':r.last_file or None,
                'slow_commands':sorted(((name,round(max(samples)*1000)) for name,samples in self.commands.items() if samples),key=lambda e:-e[1])[:3]}


def install(app,service):
    if getattr(service,'ops53',None):return service.ops53
    ops=MasterOps(app,service)
    service.ops53=ops

    async def permitted(update,context):
        if not update.effective_chat or not update.effective_user:return False
        try:
            from bot.incident_core_v62842 import GROUP,owner_from
            owner=int(owner_from(Path(__file__).resolve().parents[2],os.environ))
            if update.effective_chat.id!=int(GROUP) or update.effective_user.id!=owner:return False
            member=await context.bot.get_chat_member(int(GROUP),owner,read_timeout=8)
            return str(member.status) in ('administrator','creator','ChatMemberStatus.ADMINISTRATOR','ChatMemberStatus.OWNER')
        except (ImportError,OSError,ValueError,TypeError):return False
        except Exception as exc:
            LOG.warning('Owner permission validation failure: %s',type(exc).__name__)
            return False

    async def pulse(update,context):
        if not await permitted(update,context):return
        m=ops.pulse()
        def ms(x):return 'collecting' if x is None else str(x)+'ms'
        await update.effective_message.reply_text(
           'pulse\n'
           f'uptime · {m["uptime_seconds"]}s · tasks {m["tasks"]}\n'
           f'loop p50/p95/peak · {ms(m["lag_p50_ms"])}/{ms(m["lag_p95_ms"])}/{ms(m["lag_peak_ms"])}\n'
           f'peak RSS · {m["peak_rss_mib"]} MiB · free disk {m["disk_free_bytes"] if m["disk_free_bytes"] is not None else "collecting"} bytes\n'
           f'incidents {m["captured"]} · sent {m["sent"]} · failed {m["failed_delivery_or_processing"]}\n'
           f'queue {m["queue_depth"]} · overflow {m["dropped"]} · repeats suppressed {m["duplicates_suppressed"]}\n'
           f'last report · {m["last_report"] or "none"}\n'
           f'slow commands · {m["slow_commands"]}')
        raise ApplicationHandlerStop

    async def cache(update,context):
        if not await permitted(update,context):return
        arg=(context.args[0].lower() if context.args else 'status')
        if arg in ('status','inspect','dry-run'):
            result=await ops.sweep(False)
            await update.effective_message.reply_text(
                'cache known temporary files only\n'
                f'old folders {result["candidates"]} · eligible after 2 checks {result["eligible"]}\n'
                '48h minimum age · 30 min between checks\n'
                'nothing deleted · /cache clean removes the eligible ones')
        elif arg=='clean':
            result=await ops.sweep(True)
            await update.effective_message.reply_text(
                f'cache removed {result["removed"]} · freed {result["bytes_freed"]} bytes · skipped {result["skipped"]}')
        else:
            await update.effective_message.reply_text('/cache status · clean')
        raise ApplicationHandlerStop

    async def filecheck_work(update,context):
        origin=getattr(update.effective_message,'reply_to_message',None)
        if not origin:
            await update.effective_message.reply_text('reply to a file with /filecheck')
            return
        try:
            result=await inspect_telegram_file(context.bot,origin,ops.tmp)
            result={k:v for k,v in result.items() if k not in ('file_id','file_unique_id')}
            payload=json.dumps(result,ensure_ascii=False,sort_keys=True)[:3200]
            await update.effective_message.reply_text('BEHANC / FILECHECK\n'+payload)
        except asyncio.CancelledError:raise
        except Exception as exc:
            LOG.error('Filecheck failed: %s',type(exc).__name__,exc_info=True)
            await update.effective_message.reply_text('check unavailable · incident logged')

    async def filecheck(update,context):
        if not await permitted(update,context):return
        if ops.file_task and not ops.file_task.done():
            await update.effective_message.reply_text('a check is already running')
        else:
            ops.file_task=app.create_task(filecheck_work(update,context),update=update,name='ops53_filecheck')
        raise ApplicationHandlerStop

    # Lightweight per-command latency observation, no second task or polling loop.
    for handlers in tuple(app.handlers.values()):
        for handler in tuple(handlers):
            if not isinstance(handler,CommandHandler):continue
            fn=handler.callback
            command=','.join(sorted(getattr(handler,'commands',[]) or []))[:70] or 'unknown'
            def bind(original,label):
                @functools.wraps(original)
                async def measure(update,context):
                    t=time.perf_counter()
                    try:return await original(update,context)
                    finally:
                        elapsed=time.perf_counter()-t
                        ops.commands[label].append(elapsed)
                        if elapsed>=4:
                            LOG.warning('OP53 command latency | command=%s elapsed_ms=%.1f',label,elapsed*1000)
                return measure
            handler.callback=bind(fn,command)

    app.add_handler(CommandHandler('pulse',pulse),group=-12)
    app.add_handler(CommandHandler('cache',cache),group=-12)
    app.add_handler(CommandHandler('filecheck',filecheck),group=-12)
    return ops
