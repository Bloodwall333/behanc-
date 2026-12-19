"""Non-blocking capture and durable, truth-only incident records.

A log event is evidence, not a guaranteed application crash. Never copy client
application/version/device boilerplate into a server-side diagnostic.
"""
from __future__ import annotations
import asyncio
from collections import deque
from datetime import datetime
import hashlib
import html
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import traceback
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('America/Bahia')
LOG = logging.getLogger('behanc.ops53')
TOKEN = re.compile(r'\b\d{5,15}:[a-zA-Z0-9_-]{25,}\b')
SECRETS = re.compile(r'(?i)(\b(?:api[_-]?key|token|password|secret|authorization|cookie|session_string)\s*[=:]\s*)([^\s,;]+)')
EMAIL = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')
URL_QUERY = re.compile(r'(https?://[^\s?#]+)[?#][^\s]+')
PHONE = re.compile(r'(?<!\d)\+?\d[\d ()-]{8,}\d(?!\d)')
PATH = re.compile(r'(?<!\w)(/[^\s:]+/)(?:[^\s/]+/){1,}')
_HTTP = re.compile(r'(?i)(?:\bhttp(?:[_\s]+status)?[\s:=/-]*|\bstatus(?:_code)?[\s:=]+|\bcdn_response\s+http_status[\s:=]+)(403|429|500|502|503|504)\b|\b(403|429|500|502|503|504)\s+(?:forbidden|too many requests|internal server error|bad gateway|service unavailable|gateway timeout)\b')


def sanitized(value: object) -> str:
    """Best effort. No full traceback or user-provided message content is included."""
    s=str(value or '')[:1800]
    s=TOKEN.sub('[TOKEN_REDACTED]',s)
    s=SECRETS.sub(r'\1[REDACTED]',s)
    s=EMAIL.sub('[EMAIL_REDACTED]',s)
    s=URL_QUERY.sub(r'\1?[REDACTED]',s)
    s=PHONE.sub('[NUMBER_REDACTED]',s)
    s=PATH.sub('[PATH_REDACTED]/',s)
    return s[:900]


def classify(logger: str, message: str, level: int) -> tuple[str,str,str]:
    lower=(logger+' '+message).lower()
    code=_HTTP.search(lower)
    if code:
        num=code.group(1) or code.group(2)
        return ('REDE','http_'+num,'#rede #http'+num)
    if any(s in lower for s in ('timeout','timed out','connection reset','networkerror','dns','connecterror','connectionerror')):
        return ('REDE','network','#rede')
    if any(s in lower for s in ('startup','initialize','initialization','bootstrap','init ','inicializa')):
        return ('INICIALIZACAO','initialization','#inicializacao')
    if any(s in lower for s in ('segmentation fault','exit=139','sigsegv')):
        return ('NATIVO','native_crash','#runtime #nativo #crash')
    if any(s in lower for s in ('native_call_missing','voice presence lost')):
        return ('NATIVO','native_connection','#runtime #nativo')
    if any(s in lower for s in ('database is locked','disk full','sqlite','no space left')):
        return ('ARMAZENAMENTO','storage','#runtime #armazenamento')
    if 'event_loop_lag' in lower or 'slow handler' in lower or 'slow |' in lower:
        return ('LATENCIA','latency','#runtime #latencia')
    return ('RUNTIME','exception' if level>=logging.ERROR else 'warning','#runtime')


def relevant(record:logging.LogRecord) -> bool:
    if record.name.startswith(('behanc.ops53','asyncio')) and record.levelno < logging.ERROR:
        return False
    if record.levelno >= logging.ERROR: return True
    msg=record.getMessage().lower()
    if record.levelno >= logging.WARNING and (_HTTP.search(msg)
        or any(x in msg for x in ('exit=139','segmentation fault','native_call_missing','event_loop_lag=','permission denied','database is locked','connection reset','no space left'))):
        return True
    return False


def event_from_record(r:logging.LogRecord)->dict:
    msg=sanitized(r.getMessage())
    section, cause, tags=classify(r.name,msg,r.levelno)
    exc=''
    detail=''
    if r.exc_info and r.exc_info[0]:
        exc=r.exc_info[0].__name__
        detail=sanitized(r.exc_info[1])[:300] if r.exc_info[1] is not None else ''
    elif 'Traceback (most recent call last)' in str(r.msg):
        # Older handlers flattened the traceback into the message: the cause is
        # its last line, which the 900-character cut used to drop.
        raw=str(r.getMessage()).strip().splitlines()
        last=raw[-1].strip() if raw else ''
        exc=last.split(':',1)[0].strip()[:80] if ':' in last else last[:80]
        detail=sanitized(last.split(':',1)[1] if ':' in last else '')[:300]
        msg=sanitized(raw[0] if raw else msg)
    source_file=Path(r.pathname).name if r.pathname else 'unknown'
    source_line=int(r.lineno) if r.lineno else None
    if r.exc_info and r.exc_info[2]:
        frames=traceback.extract_tb(r.exc_info[2],limit=25)
        if frames:source_file=Path(frames[-1].filename).name;source_line=frames[-1].lineno
    return {'at':float(r.created),'level':r.levelname,'source':sanitized(r.name)[:90],
            'message':msg,'section':section,'cause':cause,'tags':tags,
            'exception':exc,'detail':detail,'file':source_file,
            'line':source_line}


def write_atomic(path:Path, content:bytes)->None:
    import uuid
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    if path.is_symlink() or path.parent.is_symlink():raise OSError('Unsafe incident destination')
    tmp=path.with_name('.'+path.name+'.'+uuid.uuid4().hex+'.tmp')
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(content);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


def serialize_event(ev:dict,ident:int)->tuple[str,str,str]:
    dt=datetime.fromtimestamp(ev['at'],ZONE)
    filename=f'Logs Berrank_{dt:%Y%m%d_%H%M%S}_{ident:06d}.log'
    # No invented steps, app version, device information, performance percentages.
    body=('Steps to reproduce:\n'
          'Not determined automatically from the runtime event.\n\n'
          'Details:\n'
          '• Product: BEHANC / Media Guard\n'
          f'• Captured at: {dt.isoformat(timespec="seconds")}\n'
          f'• Event ID: {ident:06d}\n'
          f'• Area: {ev["section"]}\n'
          f'• Severity: {ev["level"]}\n'
          f'• Cause category: {ev["cause"]}\n'
          f'• Logger: {ev["source"]}\n'
          f'• Exception type: {ev["exception"] or "not present in this log event"}\n'
          + (f'• Exception detail: {ev["detail"]}\n' if ev.get("detail") else '') +
          f'• Location: {ev["file"]}:{ev["line"] or "unknown"}\n'
          f'• Observed message: {ev["message"]}\n\n'
          f'{ev["tags"]} #Berrank\n')
    caption=(f'BEHANC | {ev["section"]} | {ev["level"]}\n'
             f'Evento: {ident:06d} | {dt:%d/%m/%Y %H:%M:%S}\n'
             f'{ev["source"]} | {ev["cause"]}\n{ev["tags"]} #Berrank')[:1024]
    return filename,body,caption


class LogTap(logging.Handler):
    def __init__(self,reporter):
        super().__init__(logging.WARNING);self.reporter=reporter
    def emit(self,record):
        try:
            if relevant(record):self.reporter.admit(event_from_record(record))
        except Exception:
            # No recursive logging from a logging handler.
            self.reporter.dropped += 1


class IncidentReporter:
    def __init__(self,app,service, *, capacity=256,minute_gap=12, hourly_max=24):
        self.app,self.service=app,service
        self.dir=Path(service.config.log_dir)/'LogsBerrank'
        self.dir.mkdir(parents=True,exist_ok=True,mode=0o700)
        if self.dir.is_symlink():raise OSError('Refusing symlink report directory')
        self.queue=asyncio.Queue(maxsize=capacity)
        self.outgoing=asyncio.Queue(maxsize=64)
        self.loop=asyncio.get_running_loop();self.thread=threading.get_ident()
        self.handler=LogTap(self)
        self.minute_gap=max(1,minute_gap)
        self.hourly_max=max(1,hourly_max)
        self.sent_at=deque();self.last_sent=0.
        self.dropped=self.captured=self.sent=self.failed=0
        self.ident=time.time_ns()//1000
        self.task=None;self.send_task=None;self.ready_for_sends=False;self.closed=False
        self.last_file='';self.duplicates=0
        self.seen={}
        self.active=False

    def admit(self,event):
        if self.closed:return
        if self.loop.is_closed():
            # Python's top-level startup exception may be logged after
            # asyncio.run() has closed the event loop. Preserve it locally.
            try:
                self.ident+=1
                name,body,_=serialize_event(event,self.ident)
                write_atomic(self.dir/name,body.encode('utf-8'))
                self.last_file=name;self.captured+=1
            except Exception:self.dropped+=1
            return
        def put():
            try:self.queue.put_nowait(event);self.captured+=1
            except asyncio.QueueFull:self.dropped+=1
        if threading.get_ident()==self.thread:put()
        else:
            try:self.loop.call_soon_threadsafe(put)
            except RuntimeError:self.dropped+=1

    async def start(self):
        if self.active:return
        self.active=True
        logging.getLogger().addHandler(self.handler)
        self.task=asyncio.create_task(self.run(),name='behanc53_incident_writer')

    async def ready(self):
        if self.closed or self.ready_for_sends:return
        self.ready_for_sends=True
        self.send_task=asyncio.create_task(self.sender(),name='behanc53_incident_sender')

    def destination(self):
        try:
            from bot.incident_core_v62842 import GROUP
            return int(GROUP)
        except (ImportError,ValueError,TypeError):return 0

    def notifications_enabled(self):
        op=getattr(self.service,'ops47',None)
        if op and not op.state.get('enabled',False):return False
        return True

    async def run(self):
        # FIFO preserves event order. Telegram sends never run in the log handler.
        while True:
            ev=await self.queue.get()
            try:await self.handle(ev)
            except asyncio.CancelledError:raise
            except Exception:
                self.failed+=1
                # Avoid recursion and accidental leakage of private details.
            finally:self.queue.task_done()

    async def handle(self,ev):
        self.ident+=1;ident=self.ident
        name,body,caption=serialize_event(ev,ident)
        dest=self.dir/name
        await asyncio.to_thread(write_atomic,dest,body.encode('utf-8'))
        self.last_file=name
        if self.destination()>=0 or not self.notifications_enabled():return
        # Slow external sends are isolated from fast local report creation.
        try:self.outgoing.put_nowait((dest,caption,ev))
        except asyncio.QueueFull:self.dropped+=1  # File still preserved.

    async def sender(self):
        while True:
            dest,caption,ev=await self.outgoing.get()
            try:
                await self.deliver(dest,caption,ev)
            except asyncio.CancelledError:raise
            except Exception:self.failed+=1
            finally:self.outgoing.task_done()

    async def deliver(self,dest,caption,ev):
        if not self.notifications_enabled():return
        chat_id=self.destination()
        if chat_id>=0:return
        fingerprint=hashlib.sha256(json.dumps([ev['source'],ev['cause'],ev['message']],ensure_ascii=False).encode()).hexdigest()
        now=time.monotonic()
        self.seen={k:t for k,t in self.seen.items() if now-t<900}
        if fingerprint in self.seen:self.duplicates+=1;return
        self.seen[fingerprint]=now
        while self.sent_at and self.sent_at[0]<now-3600:self.sent_at.popleft()
        if len(self.sent_at)>=self.hourly_max:return
        await asyncio.sleep(max(0.,self.minute_gap-(time.monotonic()-self.last_sent)))
        if not self.notifications_enabled():return
        self.last_sent=time.monotonic()
        # No blind retry of a send with unknown outcome.
        try:
            with dest.open('rb') as fp:
                await self.app.bot.send_document(chat_id=chat_id,document=fp,filename=dest.name,caption=caption,
                                                 read_timeout=25,write_timeout=25)
            self.sent+=1;self.sent_at.append(time.monotonic())
        except asyncio.CancelledError:raise
        except Exception:self.failed+=1

    async def close(self):
        if self.closed:return
        self.closed=True
        logging.getLogger().removeHandler(self.handler)
        if self.task:
            try:await asyncio.wait_for(self.queue.join(),timeout=3)
            except asyncio.TimeoutError:pass
            self.task.cancel();await asyncio.gather(self.task,return_exceptions=True)
        if self.send_task:
            self.send_task.cancel();await asyncio.gather(self.send_task,return_exceptions=True)
