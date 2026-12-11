"""Runtime incident capture and read-only group health. Uses the existing bot."""
from __future__ import annotations
import asyncio
import contextvars
import io
import inspect
import logging
import os
from pathlib import Path
import queue
import time
from .incident_core_v62842 import GROUP,IncidentStore,incident,owner_from,caption
from .profile_photos_v62842 import loader

SUPPRESS=contextvars.ContextVar('be42_suppress_alert',default=False)
LOG=logging.getLogger('media_guard.be42_alerts')

async def disk(fn,*args,**kwargs):
    """Finish a state write before cancellation can start shutdown I/O."""
    task=asyncio.create_task(asyncio.to_thread(fn,*args,**kwargs))
    try:return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise

class Capture(logging.Handler):
    def __init__(self,reporter):super().__init__(logging.ERROR);self.reporter=reporter
    def emit(self,record):
        if SUPPRESS.get() or record.name.startswith(('media_guard.be42_alerts','httpx','httpcore')):return
        try:
            error=record.exc_info[1] if record.exc_info else None
            self.reporter.submit(incident(record.name,error,error_class=None if error else 'LoggedError'))
        except Exception:pass

class Reporter:
    def __init__(self,service,app):
        self.s=service;self.app=app;self.queue=queue.Queue(maxsize=256);self.dropped=0
        self.store=None;self.closed=False;self.task=None;self.capture=Capture(self)
        self.original_record=None;self.original_loop=None;self.loop=None
        self.admin=None;self.admin_until=0;self.owner=None
        self.next_local_notice=0

    def submit(self,item):
        if self.closed or SUPPRESS.get():return
        try:self.queue.put_nowait(item)
        except queue.Full:self.dropped+=int(item.get('count',1))

    def start(self):
        # Avoid opening state files until the worker can offload the I/O.
        self.loop=asyncio.get_running_loop();self.original_loop=self.loop.get_exception_handler()
        def loop_error(loop,context):
            exc=context.get('exception')
            self.submit(incident('asyncio.background',exc,error_class=None if exc else 'UnretrievedTask'))
            token=SUPPRESS.set(True)
            try:
                if self.original_loop:self.original_loop(loop,context)
                else:loop.default_exception_handler(context)
            finally:SUPPRESS.reset(token)
        self.loop_error=loop_error;self.loop.set_exception_handler(loop_error)
        logging.getLogger().addHandler(self.capture)
        root=logging.getLogger()
        # Existing redaction filters can remove exc_info while formatting.
        # Capture structural frames first; never copy message text.
        root.handlers=[self.capture,*[h for h in root.handlers if h is not self.capture]]
        self.original_record=self.s.errors.record
        async def record(*args,**kwargs):
            # Preserve every argument accepted by the existing ErrorIndex.
            try:
                category=args[0] if args else kwargs.get('category','application')
                error=args[1] if len(args)>1 else kwargs.get('error')
                chat_id=args[2] if len(args)>2 else kwargs.get('chat_id')
                if chat_id is None or int(chat_id)==GROUP:
                    self.submit(incident(category,error if isinstance(error,BaseException) else None))
            except Exception:pass
            return await self.original_record(*args,**kwargs)
        self.record_wrapper=record;self.s.errors.record=record
        self.task=asyncio.create_task(self.run(),name='be42-incidents')
        return self

    async def drain(self):
        if self.store is None:
            self.store=await disk(IncidentStore,Path(self.s.config.data_dir)/'integrity42'/'runtime','runtime')
        def update():
            while True:
                try:self.store.add(self.queue.get_nowait())
                except queue.Empty:break
            self.store.overflow+=self.dropped;self.dropped=0;self.store.save()
        await disk(update)

    async def verified_admin(self):
        if int(os.environ.get('VOICE_CHAT_ID','0'))!=GROUP:raise ValueError('Group configuration changed')
        allowed={x.strip() for x in os.environ.get('MEDIAGUARD_ALLOWED_GROUP_IDS','').split(',')}
        if allowed!={str(GROUP)}:raise ValueError('Group allowlist changed')
        self.owner=owner_from(Path(__file__).resolve().parent.parent,os.environ)
        if self.admin and time.monotonic()<self.admin_until:return self.admin
        member=await self.s.bot.get_chat_member(GROUP,self.owner,read_timeout=6,connect_timeout=3,pool_timeout=3)
        if member.status not in ('creator','administrator'):raise ValueError('Configured owner is not a group administrator')
        if int(member.user.id)!=self.owner:raise ValueError('Administrator identity mismatch')
        self.admin=member.user;self.admin_until=time.monotonic()+600;return self.admin

    async def flush(self):
        if self.app is not None and not self.app.running:return
        if self.store is None or not self.store.pending or time.time()<self.store.next_send:return
        token=SUPPRESS.set(True)
        try:
            try:admin=await self.verified_admin()
            except asyncio.CancelledError:raise
            except Exception:
                self.store.next_send=time.time()+600
                await disk(self.store.save)
                LOG.warning('BE42 alerts pending: group administrator could not be validated')
                return
            batch=await disk(self.store.prepare)
            if batch is None:return
            path,_,_,meta=batch
            try:
                raw=await disk(path.read_bytes)
                doc=io.BytesIO(raw)
                first=meta.get('errors',[{}])[0] if meta.get('errors') else {}
                part=first.get('component','runtime')
                err=first.get('error_class','incident')
                import re
                label=lambda s:re.sub(r'[^a-z0-9_]+','_',str(s).lower()).strip('_')[:38] or 'runtime'
                display_name='ville_'+label(part)+'_'+label(err)+'_'+path.name[-27:]
                doc.name=display_name  # BE47_OPS_RUNTIME
                await self.s.bot.send_document(chat_id=GROUP,document=doc,filename=display_name,
                    caption=caption(self.owner,admin,meta),parse_mode='HTML',
                    connect_timeout=8,read_timeout=20,write_timeout=30,pool_timeout=8)
                outcome='sent'
            except asyncio.CancelledError:
                await disk(self.store.finish,batch,'uncertain');raise
            except Exception as exc:
                name=type(exc).__name__
                # Only explicit API rejection is safe for a later attempt.
                outcome='definite_failure' if name in ('BadRequest','Forbidden','RetryAfter') else 'uncertain'
                await disk(self.store.finish,batch,outcome)
                if name=='RetryAfter':
                    delay=getattr(exc,'retry_after',600)
                    if hasattr(delay,'total_seconds'):delay=delay.total_seconds()
                    self.store.next_send=time.time()+max(600,float(delay));await disk(self.store.save)
                LOG.warning('BE42 incident delivery %s; local report retained',outcome)
                return
            await disk(self.store.finish,batch,outcome)
        finally:SUPPRESS.reset(token)

    async def run(self):
        first=True;next_audit=time.monotonic()+60;next_prune=time.monotonic()+1800
        while True:
            try:
                await self.drain()
                if not first:await self.flush()
                if time.monotonic()>=next_audit:
                    next_audit=time.monotonic()+900
                    from .gc.store import day_for
                    async with self.s.gc.db.lock:
                        from .count_evidence_v62842 import audit
                        report=await audit(self.s.gc.db.conn,GROUP,day_for(time.time()))
                    if not report['aggregate_match'] or not report['incremental_match']:
                        self.submit(incident('gc.integrity',cause='counter',error_class='CounterEvidenceMismatch'))
                if time.monotonic()>=next_prune:
                    next_prune=time.monotonic()+1800;loader(self.s).prune()
            except asyncio.CancelledError:raise
            except Exception as exc:
                # A failing spool must never recurse into itself or stop polling.
                if time.monotonic()>=self.next_local_notice:
                    LOG.warning('BE42 local diagnostics unavailable: %s',type(exc).__name__)
                    self.next_local_notice=time.monotonic()+60
            first=False
            await asyncio.sleep(30 if self.store and self.store.pending else 5)

    async def close(self):
        self.closed=True;logging.getLogger().removeHandler(self.capture)
        if self.s.errors.record is self.record_wrapper:self.s.errors.record=self.original_record
        if self.loop.get_exception_handler() is self.loop_error:self.loop.set_exception_handler(self.original_loop)
        if self.task:
            self.task.cancel();await asyncio.gather(self.task,return_exceptions=True)
        try:await self.drain()
        except Exception:pass
        await loader(self.s).close()

def install(service,app):
    if getattr(service,'integrity42',None):return service.integrity42
    expected=int(os.environ.get('VOICE_CHAT_ID','0'))
    if expected!=GROUP:raise RuntimeError('Integrity v42 group does not match configuration')
    # Observe before any exclusive command route, including late extensions.
    # Retain the original countability checks and database deduplication.
    for group,handlers in list(app.handlers.items()):
        for handler in list(handlers):
            callback=inspect.unwrap(getattr(handler,'callback',lambda:None))
            if getattr(callback,'__self__',None) is service.gc and getattr(callback,'__name__','')=='track':
                app.remove_handler(handler,group)
    from telegram.ext import MessageHandler,filters
    priority=min([0,*app.handlers])-1
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.UpdateType.MESSAGE,service.gc.track),group=priority)
    reporter=Reporter(service,app).start();service.integrity42=reporter
    from .integrity_commands_v62842 import register
    register(service,app)
    return reporter
