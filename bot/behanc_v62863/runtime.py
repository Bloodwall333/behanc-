"""One maintenance coordinator, lifecycle-bound and independent of Telegram I/O."""
from __future__ import annotations

import asyncio
import copy
import fcntl
import functools
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import weakref

from telegram.ext import ApplicationHandlerStop, CommandHandler
from . import cleaner
from ..behanc_v62862.commands import DESCRIPTIONS, PublicError
from ..behanc_v62862.presentation import card

LOG = logging.getLogger('behanc.maintenance63')
FIELDS = ('_folder','folder','path','file','current','queue','_prepared','_prefetch',
          '_pending','upload_selection','upload_inbox','entries','pending','inbox',
          'source_path','output_path','temporary','input_path')


def human(size):
    size = max(0, int(size or 0))
    for unit in ('b','kb','mb','gb','tb'):
        if size < 1024 or unit == 'tb':
            return f'{size:.1f} {unit}' if unit != 'b' else str(size)+' b'
        size /= 1024


class Maintenance:
    def __init__(self, runtime):
        self.r, self.s = runtime, runtime.s
        self.data = Path(self.s.config.data_dir).absolute()
        self.directory = self.data/'behanc63'
        self.state_path = self.directory/'maintenance.json'
        self.state = {'schema':63,'enabled':True,'observed':{},'last':{},'total_removed':0,'total_bytes':0}
        self.ready = False
        self.enabled = True
        self.closed = False
        self.task = None
        self.worker = None
        self.mutex = asyncio.Lock()
        self.stop = threading.Event()
        self.leases = {}
        self.lease_lock = threading.RLock()
        self.patches = []
        self.next_at = None
        self.last_at = 0.0
        self.free_bytes = None
        self.last_reference = None
        self.interval = 1800

    def save(self):
        if any(p.is_symlink() for p in (self.directory, self.state_path, self.data)):
            raise OSError('maintenance state path is symbolic')
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix='.maintenance63-', dir=self.directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(self.state, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.state_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def load(self):
        if self.directory.is_symlink() or self.state_path.is_symlink():
            raise OSError('maintenance state path is symbolic')
        if self.state_path.is_file():
            if self.state_path.stat().st_size > 200_000:
                raise ValueError('maintenance state exceeds its bound')
            obj = json.loads(self.state_path.read_text('utf-8'))
            if obj.get('schema') != 63 or type(obj.get('enabled')) is not bool or not isinstance(obj.get('observed'), dict):
                raise ValueError('maintenance state is incompatible')
            if any(type(obj.get(key)) is not int or obj[key] < 0 for key in ('total_removed','total_bytes')) or not isinstance(obj.get('last'), dict):
                raise ValueError('maintenance counters are invalid')
            self.state.update({k:obj[k] for k in self.state if k in obj})
            self.state['observed'] = {k:v for k,v in list(self.state['observed'].items())[:512]
                if isinstance(k,str) and isinstance(v,dict) and isinstance(v.get('signature'),str)}
        self.enabled = self.state['enabled']
        self.free_bytes = shutil.disk_usage(self.data).free
        self.save()

    def patched(self, obj, name, replacement):
        original = getattr(obj, name)
        setattr(obj, name, replacement)
        self.patches.append((obj, name, original, replacement))

    def integrate(self):
        # The old age-only sweep is disabled while this coordinator owns the
        # lifecycle. Old callers retain their return keys and never delete twice.
        legacy = sys.modules.get('bot.temp_cleanup')
        if legacy:
            original = getattr(legacy, 'clean_orphaned_media', None)
            if original:
                def deferred(*args, **kwargs):
                    return {'deleted':0,'bytes_freed':0}
                for module in tuple(sys.modules.values()):
                    if module and getattr(module, '__name__', '').startswith('bot') and getattr(module, 'clean_orphaned_media', None) is original:
                        self.patched(module, 'clean_orphaned_media', deferred)
        for attr in ('ops53','ops47'):
            obj = getattr(self.s, attr, None)
            if obj and callable(getattr(obj, 'sweep', None)):
                def wrap(instance, kind):
                    async def coordinated(*args, **kwargs):
                        delete = bool(args[0]) if kind == 'ops53' and args else not kwargs.get('dry', False)
                        result = await self.collect(delete=delete, force=False)
                        return {**result, 'bytes':result['bytes_freed'], 'deleted':result['removed']}
                    return coordinated
                self.patched(obj, 'sweep', wrap(obj, attr))

        original_temp = tempfile.mkdtemp
        @functools.wraps(original_temp)
        def mkdtemp(*args, **kwargs):
            value = original_temp(*args, **kwargs)
            try:
                if isinstance(value, str) and cleaner.classify(Path(value).absolute(), self.data):
                    cleaner.mark(Path(value).absolute(), self.data)
            except Exception as exc:
                self.r.index.capture('maintenance.mark', exc)
            return value
        self.patched(tempfile, 'mkdtemp', mkdtemp)

        cls = tempfile.TemporaryDirectory
        original_init, original_cleanup = cls.__init__, cls.cleanup
        @functools.wraps(original_init)
        def temp_init(obj, *args, **kwargs):
            original_init(obj, *args, **kwargs)
            try:
                path = Path(obj.name).absolute()
                if cleaner.classify(path, self.data):
                    key = id(obj)
                    def released(ref):
                        with self.lease_lock:
                            self.leases.pop(key, None)
                    reference = weakref.ref(obj, released)
                    with self.lease_lock:
                        self.leases[key] = (reference, path)
            except Exception as exc:
                self.r.index.capture('maintenance.lease', exc)
        @functools.wraps(original_cleanup)
        def temp_cleanup(obj, *args, **kwargs):
            try:
                return original_cleanup(obj, *args, **kwargs)
            finally:
                with self.lease_lock:
                    self.leases.pop(id(obj), None)
        self.patched(cls, '__init__', temp_init)
        self.patched(cls, 'cleanup', temp_cleanup)

    def references(self):
        paths, visited = set(), set()
        budget = 2000
        def walk(value, depth=0):
            nonlocal budget
            if value is None or id(value) in visited:
                return
            budget -= 1
            if budget < 0 or depth > 9:
                raise RuntimeError('active reference snapshot exceeded its bound')
            visited.add(id(value))
            if isinstance(value, (Path, str)):
                text = str(value)
                if text.startswith('/') and cleaner.within(text, self.data) and Path(text) != self.data:
                    paths.add(Path(text))
                return
            if isinstance(value, dict):
                for child in value.values():
                    walk(child, depth+1)
            elif isinstance(value, (tuple,list,set,frozenset)):
                for child in value:
                    walk(child, depth+1)
            else:
                for name in FIELDS:
                    child = getattr(value, name, None)
                    if child is not None and not callable(child):
                        walk(child, depth+1)
        with self.lease_lock:
            paths.update(path for reference, path in self.leases.values() if reference() is not None)
        owners = [getattr(self.s, name, None) for name in ('music','screen','links','screen_links','voice')]
        for handlers in self.r.app.handlers.values():
            for handler in handlers:
                callback, seen = handler.callback, set()
                while callback and id(callback) not in seen:
                    seen.add(id(callback))
                    owner = getattr(callback, '__self__', None)
                    if owner and owner is not self and owner is not self.r and owner is not self.r.commands:
                        owners.append(owner)
                    callback = getattr(callback, '__wrapped__', None)
        for owner in owners:
            walk(owner)
        return paths

    def busy(self):
        # BEHANC_CONSOLIDATED_1_BUSY: defer storage work during native playback.
        if bool(getattr(getattr(self.s, 'screen', None), 'busy', False)) or getattr(getattr(self.s, 'music', None), 'current', None) is not None:
            return True
        transfer = getattr(getattr(self.s, 'responsive52', None), 'task', None)
        return bool(transfer and not transfer.done()) or any(
            not t.done() and t.get_name().startswith('autotranscribe:') for t in asyncio.all_tasks())

    def _collect(self, active, delete):
        if self.directory.is_symlink():
            raise OSError('maintenance directory is symbolic')
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.directory/'sweep.lock'
        handle = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {**cleaner.empty(),'deferred':'another sweep is active'}
            result, future = cleaner.sweep(self.data, self.state['observed'], delete=delete,
                                           active=active, stop=self.stop)
            self.state['observed'] = future
            self.free_bytes = shutil.disk_usage(self.data).free
            self.state['last'] = {**result,'at':int(time.time()),'deleted':bool(delete)}
            self.state['total_removed'] += result['removed']
            self.state['total_bytes'] += result['bytes_freed']
            self.save()
            return result
        finally:
            os.close(handle)

    async def collect(self, *, delete=True, force=False):
        if self.closed or not self.ready:
            return {**cleaner.empty(),'deferred':'maintenance is not ready'}
        async with self.mutex:
            if not force and (not self.enabled or self.last_at and time.monotonic()-self.last_at < self.interval):
                return {**cleaner.empty(),'deferred':'waiting for the next cycle'}
            if self.busy():
                return {**cleaner.empty(),'deferred':'a transfer or transcription is active'}
            try:
                active = self.references()
                self.worker = asyncio.create_task(asyncio.to_thread(self._collect, active, delete), name='behanc63_sweep_worker')
                result = await asyncio.shield(self.worker)
                self.last_at = time.monotonic()
                if result.get('errors'):
                    self.last_reference = self.r.index.capture('maintenance.verification',
                        'cleanup verification was incomplete; unsafe candidates were preserved; issues='+str(result['errors']))
                return result
            except asyncio.CancelledError:
                self.stop.set()
                if self.worker:
                    try:
                        await asyncio.shield(self.worker)
                    except Exception as exc:
                        self.r.index.capture('maintenance.shutdown', exc)
                raise
            except Exception as exc:
                self.last_reference = self.r.index.capture('maintenance.sweep', exc)
                return {**cleaner.empty(),'errors':1}

    def trim_memory(self):
        # Only this extension's expired counters; never sessions, queues or media.
        now = time.monotonic()
        self.r._rates = {k:q for k,q in self.r._rates.items() if q and now-q[-1] < 60}
        self.r._notified = {k:v for k,v in self.r._notified.items() if now-v < 60}

    async def run(self):
        delay = 60
        while not self.closed:
            self.next_at = time.time()+delay
            await asyncio.sleep(delay)
            self.trim_memory()
            if self.enabled:
                await self.collect(delete=True)
            delay = self.interval

    async def start(self):
        if self.task or self.closed:
            return
        try:
            await asyncio.to_thread(self.load)
            self.ready = True
        except Exception as exc:
            self.enabled = False
            self.last_reference = self.r.index.capture('maintenance.startup', exc)
            return
        self.task = asyncio.create_task(self.run(), name='behanc63_maintenance')

    async def close(self):
        if self.closed:
            return
        self.closed = True
        self.stop.set()
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.worker and not self.worker.done():
            try:
                await asyncio.shield(self.worker)
            except Exception as exc:
                self.r.index.capture('maintenance.shutdown', exc)
        for obj, name, original, wrapped in reversed(self.patches):
            if getattr(obj, name) is wrapped:
                setattr(obj, name, original)

    async def command(self, update, context):
        self.r.commands.owner_dm(update)
        name = self.r.command_name(update)
        args = list(context.args or [])
        if not self.r.rate(('maintenance_command', name, update.effective_user.id), 1, 5):
            raise PublicError('please wait a few seconds before repeating this request')
        action = args[0].lower() if args else 'status'
        if len(args) > 1 or (name == 'storage' and args) or action not in ('status','scan','now','on','off'):
            raise PublicError('use storage or cleanup status, scan, now, on or off')
        if action in ('on','off'):
            if not self.ready:
                raise PublicError('maintenance state is unavailable. check the local incident index')
            async with self.mutex:
                self.state['enabled'] = action == 'on'
                await asyncio.to_thread(self.save)
                self.enabled = self.state['enabled']
            await self.r.say(update, card('automatic cleanup enabled' if self.enabled else 'automatic cleanup paused'))
        elif action in ('scan','now'):
            result = await self.collect(delete=action == 'now', force=True)
            if result.get('deferred'):
                await self.r.say(update, card('cleanup deferred', result['deferred']))
            else:
                if result['errors']:
                    text = 'some files could not be verified and were preserved.'
                    if self.last_reference:
                        text += ' reference ' + self.last_reference + '.'
                elif result['removed']:
                    text = str(result['removed'])+' temporary folders removed ('+human(result['bytes_freed'])+'); '+human(self.free_bytes)+' free.'
                elif result['candidates']:
                    text = str(result['candidates'])+' temporary folders checked; '+str(result['eligible'])+' eligible.'
                    if not result['eligible']:
                        text += ' another unchanged check after 30 minutes is required.'
                else:
                    text = 'no unused temporary files are eligible for removal.'
                if result['protected']:
                    text += ' '+str(result['protected'])+' active folders preserved.'
                if result['limited']:
                    text += ' scan reached its work limit.'
                await self.r.say(update, card('cleanup complete' if action == 'now' and not result['errors'] else 'temporary storage check',text))
        else:
            self.free_bytes = await asyncio.to_thread(lambda:shutil.disk_usage(self.data).free)
            last = self.state['last']
            await self.r.say(update, card('storage',
                human(self.free_bytes)+' free; automatic cleanup '+('on' if self.enabled else 'off')+'.',
                'cycle every 30 minutes; '+str(self.state['total_removed'])+' temporary folders removed in total.',
                (str(last.get('removed',0))+' removed in the last pass; '+human(last.get('bytes_freed',0))+' of temporary data.') if last else 'waiting for the first check.'))
        raise ApplicationHandlerStop


def install(runtime):
    current = getattr(runtime, 'maintenance63', None)
    if current:
        return current
    manager = Maintenance(runtime)
    runtime.maintenance63 = manager
    manager.integrate()
    DESCRIPTIONS.update(storage='view temporary storage and free space', cleanup='control safe automatic cleanup')
    runtime.app.add_handler(CommandHandler(('storage','cleanup'), manager.command), group=-999_900)
    return manager
