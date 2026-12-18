"""Non-invasive BEHANC core liveness instrumentation.

A healthy voice worker is not evidence that Telegram polling is healthy.
This module never initiates/stops polling, restarts processes, sends messages,
reads credentials, or updates XP, sessions, or the bot database.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
from pathlib import Path
import threading
import time
from telegram import Update
from telegram.ext import TypeHandler

LOG=logging.getLogger('behanc.health89')

class Monitor:
    def __init__(self, app, service):
        self.app=app
        self.s=service
        self.started=time.monotonic()
        self.last_loop_tick=time.monotonic()
        self.last_update_at=0.0
        self.updates=0
        self.commands=0
        self.last_command=''
        self.last_report=0.0
        self.last_stall=0.0
        self.last_missing=0.0
        self.root=Path(service.config.data_dir).parent/'.behanc_health89'
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        os.chmod(self.root,0o700)
        self._stop=threading.Event()
        self.task=None

    async def observe(self, update, context):
        self.updates+=1
        self.last_update_at=time.monotonic()
        msg=getattr(update,'effective_message',None)
        content=getattr(msg,'text',None) or ''
        if content.startswith('/'):
            self.commands+=1
            self.last_command=content.split(None,1)[0].split('@',1)[0][:40]
            if self.commands<=5 or self.commands%50==0:
                LOG.info('CORE89 | COMMAND_SEEN | count=%d | name=%s', self.commands,self.last_command)
        # Do not call Telegram API or block other command handlers.

    def snapshot(self):
        now=time.monotonic()
        try:running=bool(getattr(self.app,'running',False))
        except Exception:running=False
        try:polling=bool(getattr(getattr(self.app,'updater',None),'running',False))
        except Exception:polling=False
        try:qsize=int(self.app.update_queue.qsize())
        except Exception:qsize=-1
        return {'version':'6.28.89','pid':os.getpid(),
                'uptime_seconds':round(now-self.started,1),
                'last_loop_age_seconds':round(now-self.last_loop_tick,2),
                'last_update_age_seconds':round(now-self.last_update_at,1) if self.last_update_at else None,
                'commands_seen':self.commands,'updates_seen':self.updates,
                'last_command':self.last_command,'application_running':running,
                'polling_running':polling,'update_queue':qsize,
                'updated_unix':time.time()}

    def save(self, state):
        p=self.root/'status.json'
        name=p.with_name(f'.status.{os.getpid()}.tmp')
        try:
            with name.open('w',encoding='utf-8') as f:
                json.dump(state,f,sort_keys=True,indent=2)
                f.flush()
            os.replace(name,p)
            os.chmod(p,0o600)
        except OSError as exc:
            LOG.warning('CORE89 | could not save liveness state (%s)',type(exc).__name__)
            try:name.unlink(missing_ok=True)
            except OSError:pass

    def beat(self,now,lag):
        self.last_loop_tick=now

    async def pulse(self):
        try:
            while not self._stop.is_set():
                self.last_loop_tick=time.monotonic()
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            raise

    def thread(self):
        missing=0
        while not self._stop.wait(15):
            snap=self.snapshot()
            self.save(snap)
            now=time.monotonic()
            # Do not treat an idle update queue or lack of new commands as failure.
            # A blocked event loop is observable from an independent thread.
            if snap['last_loop_age_seconds']>45 and now-self.last_stall>60:
                self.last_stall=now
                LOG.error('CORE89 | LOOP_STALL | age=%.1fs | queue=%d | check blocking SQLite/API/CPU',
                          snap['last_loop_age_seconds'],snap['update_queue'])
            if snap['uptime_seconds']>100 and snap['application_running'] and not snap['polling_running']:
                missing+=1
                if missing>=4 and now-self.last_missing>120:
                    self.last_missing=now
                    LOG.error('CORE89 | POLLING_MISSING | application running but updater not running; supervisor inspection required')
            else:
                missing=0
            if now-self.last_report>120:
                self.last_report=now
                LOG.info('CORE89 | STATUS | poll=%s app=%s lag=%.1fs updates=%d commands=%d queue=%d',
                         snap['polling_running'],snap['application_running'],snap['last_loop_age_seconds'],
                         snap['updates_seen'],snap['commands_seen'],snap['update_queue'])


def install(app,service):
    existing=getattr(service,'behanc_health89',None)
    if existing:return existing
    mon=Monitor(app,service)
    # This handler observes command arrivals BEFORE group admission and does
    # not return ApplicationHandlerStop. Logging is sampled to avoid flood.
    app.add_handler(TypeHandler(Update,mon.observe),group=-1_000_010)
    shared=getattr(getattr(service,'runtime_health',None),'add_listener',None)
    if shared is not None:
        shared(mon.beat)   # shared 1 s loop beat; no private 2 s task
    else:
        mon.task=asyncio.get_running_loop().create_task(mon.pulse(),name='behanc89_loop_pulse')
    threading.Thread(target=mon.thread,name='behanc89_health',daemon=True).start()
    service.behanc_health89=mon
    LOG.info('CORE89 | observer installed | no restart or Telegram messages')
    return mon
