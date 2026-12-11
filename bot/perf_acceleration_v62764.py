"""BEHANC v6.27.64: bounded, reversible process-local Bot API read/media acceleration.

Conservative: no session/voice, message deletion, transactions, rates or handler order
are changed. Successful read-only API results are cached briefly; upload reuse is
allowed ONLY for exactly identical photo bytes, after a successful prior send.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from functools import wraps
import hashlib
import inspect
import logging
import os
import time

LOG = logging.getLogger('media_guard.performance64')
VERSION = '6.27.64'


def _flag(key, default='1'):
    return os.getenv(key, default).strip().lower() not in ('0', 'false', 'off', 'no')


class _ReadCache:
    """TTL + bounded LRU + per-key singleflight, strictly positive results."""
    def __init__(self, *, ttl: float, capacity: int):
        self.ttl = ttl
        self.capacity = capacity
        self.store = OrderedDict()
        self.pending = {}

    async def get(self, key, fetch):
        now = time.monotonic()
        pair = self.store.get(key)
        if pair is not None:
            until, value = pair
            if until > now:
                self.store.move_to_end(key)
                return value, True
            del self.store[key]
        task = self.pending.get(key)
        if task is None:
            async def call():
                result = await fetch()
                if result is not None:
                    self.store[key] = (time.monotonic() + self.ttl, result)
                    self.store.move_to_end(key)
                    while len(self.store) > self.capacity:
                        self.store.popitem(last=False)
                return result
            task = asyncio.create_task(call(), name='mg64_read_cache')
            self.pending[key] = task
            def discard(done):
                if self.pending.get(key) is done:
                    self.pending.pop(key, None)
                # Consume exceptions if all waiting consumers were cancelled.
                if not done.cancelled():
                    try: done.exception()
                    except Exception: pass
            task.add_done_callback(discard)
        # MG112_CACHE_WAIT: cancellation of a caller does not cancel shared work.
        # Do not create an orphaned shield Future on Python 3.14.
        await asyncio.wait({task}, return_when=asyncio.FIRST_COMPLETED)
        return task.result(), False


class _PhotoCache:
    def __init__(self, ttl=1800, capacity=96):
        self.ttl, self.capacity = ttl, capacity
        self.store = OrderedDict()

    def get(self, key):
        pair = self.store.get(key)
        if not pair:
            return None
        when, fid = pair
        if when <= time.monotonic():
            self.store.pop(key, None)
            return None
        self.store.move_to_end(key)
        return fid

    def set(self, key, fid):
        self.store[key] = (time.monotonic()+self.ttl, fid)
        self.store.move_to_end(key)
        while len(self.store)>self.capacity:
            self.store.popitem(last=False)


def _photo_bytes(source):
    """Do not open files, consume streams or inspect URLs; only memory-owned bytes."""
    if isinstance(source, bytes):
        data = source
    elif isinstance(source, bytearray):
        data = source
    elif hasattr(source, 'input_file_content'):
        data = source.input_file_content
    elif callable(getattr(source, 'getbuffer', None)):
        # BytesIO: getbuffer leaves position unchanged, as required by PTB.
        data = source.getbuffer()
    else:
        return None
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return None
    n = len(data)
    if n < 2048 or n > 8_000_000:
        return None
    if not (bytes(data[:3]) == b'\xff\xd8\xff' or bytes(data[:8]) == b'\x89PNG\r\n\x1a\n' or
            bytes(data[:4]) == b'RIFF' and bytes(data[8:12]) == b'WEBP'):
        return None
    return n, hashlib.sha256(data).digest()


class Acceleration64:
    def __init__(self, service, perf=None):
        self.service = service
        self.bot = service.bot
        self.perf = perf
        self.read_caches = {
            'get_me': _ReadCache(ttl=180, capacity=1),
            'get_user_profile_photos': _ReadCache(ttl=45, capacity=256),
            'get_file': _ReadCache(ttl=120, capacity=256),
        }
        self.photo_cache = _PhotoCache()
        self.installed = []

    def record(self, layer, label, elapsed=0., failed=False):
        recorder = getattr(self.perf, 'record', None)
        if callable(recorder):
            recorder(layer, label, elapsed, failed)

    def _patch_method(self, name, factory):
        cls = type(self.bot)
        old = getattr(cls, name, None)
        if not inspect.iscoroutinefunction(old):
            return False
        if getattr(old, '__mg_accel64_wrapped__', False):
            return False
        replacement = factory(old)
        replacement.__mg_accel64_wrapped__ = True
        setattr(cls, name, replacement)
        self.installed.append(name)
        return True

    def _read_factory(self, name):
        cache = self.read_caches[name]
        def factory(original):
            @wraps(original)
            async def wrapped(bot, *args, **kwargs):
                if bot is not self.bot:
                    return await original(bot, *args, **kwargs)
                key = None
                # Opt out on custom timeout or alternate inputs; do not alter semantics.
                if name == 'get_me':
                    if not args and not kwargs:
                        key = ('self',)
                elif name == 'get_user_profile_photos':
                    allowed = {'user_id','offset','limit'}
                    if not (set(kwargs)-allowed) and len(args) <= 3:
                        uid = args[0] if args else kwargs.get('user_id')
                        ofs = args[1] if len(args)>1 else kwargs.get('offset')
                        lim = args[2] if len(args)>2 else kwargs.get('limit')
                        if isinstance(uid, int) and ofs in (None, 0) and lim in (None, 1):
                            key = (uid,ofs,lim)
                elif name == 'get_file':
                    if len(args) <= 1 and set(kwargs) <= {'file_id'}:
                        fid = args[0] if args else kwargs.get('file_id')
                        if isinstance(fid,str) and len(fid)<1024:
                            key = (fid,)
                if key is None:
                    return await original(bot, *args, **kwargs)
                begin = time.perf_counter()
                try:
                    result, hit = await cache.get(key, lambda: original(bot,*args,**kwargs))
                except BaseException:
                    self.record('accel64', name+'_failure', time.perf_counter()-begin, True)
                    raise
                self.record('accel64', name+('_hit' if hit else '_miss'), time.perf_counter()-begin)
                return result
            return wrapped
        return factory

    def _photo_factory(self, original):
        @wraps(original)
        async def wrapped(bot, *args, **kwargs):
            if bot is not self.bot:
                return await original(bot,*args,**kwargs)
            source = args[1] if len(args)>=2 else kwargs.get('photo')
            try:
                key = _photo_bytes(source)
            except (TypeError, ValueError, OSError):
                key = None
            if key is None:
                return await original(bot,*args,**kwargs)
            prev = self.photo_cache.get(key)
            if prev is not None:
                try:
                    if len(args) >= 2:
                        modified = list(args)
                        modified[1] = prev
                        result = await original(bot,*modified,**kwargs)
                    else:
                        result = await original(bot,*args,**{**kwargs,'photo':prev})
                    self.record('accel64','photo_file_id_reused')
                    return result
                except Exception as exc:
                    # Only a definitive rejected file ID may trigger fallback.
                    # Timeouts/RetryAfter MUST NOT blindly retry: duplicate sends.
                    if type(exc).__name__ != 'BadRequest' or not any(
                        token in str(exc).lower() for token in
                        ('wrong file identifier','file_id_invalid','file reference expired')):
                        raise
                    self.photo_cache.store.pop(key,None)
                    self.record('accel64','photo_file_id_invalid')
            msg = await original(bot,*args,**kwargs)
            try:
                photo = getattr(msg,'photo',None)
                fid = getattr(photo[-1],'file_id',None) if photo else None
                if isinstance(fid,str) and fid:
                    self.photo_cache.set(key,fid)
                    self.record('accel64','photo_cache_populated')
            except (AttributeError,IndexError,TypeError):
                pass
            return msg
        return wrapped

    def _wrap_service(self, obj, name, group):
        if obj is None:
            return False
        original = getattr(obj,name,None)
        if not inspect.iscoroutinefunction(original) or getattr(original,'__mg_accel64_wrapped__',False):
            return False
        @wraps(original)
        async def wrapped(*args,**kwargs):
            start = time.perf_counter()
            failed = False
            try:
                return await original(*args,**kwargs)
            except BaseException as exc:
                failed = not isinstance(exc, asyncio.CancelledError)
                raise
            finally:
                self.record(group,name,time.perf_counter()-start,failed)
        wrapped.__mg_accel64_wrapped__ = True
        try:
            setattr(obj,name,wrapped)
            return True
        except (AttributeError,TypeError):
            return False

    def install(self):
        if not _flag('MG_FAST64_ENABLED'):
            LOG.info('PERF64 disabled')
            return self
        for name in ('get_me','get_file','get_user_profile_photos'):
            if _flag('MG_FAST64_CACHE_'+name.upper()):
                self._patch_method(name,self._read_factory(name))
        if _flag('MG_FAST64_REUSE_PHOTOS'):
            self._patch_method('send_photo',self._photo_factory)
        # Boundaries provide actionable breakdowns of long handler durations.
        instrumented = 0
        for obj,group,names in (
            (getattr(getattr(self.service,'music',None),'media',None),'music_phase',('lookup',)),
            (getattr(getattr(self.service,'xp',None),'db',None),'xp_phase',('top','rank','settings','privacy','accept')),
            (getattr(self.service,'xp',None),'xp_phase',('avatar',)),
            (getattr(self.service,'publications',None),'publish_phase',('commit','rollback_sent','seen')),
            (getattr(getattr(self.service,'automation',None),'content',None),'content_phase',('quiz','meme','videos','encyclopedia')),
            (getattr(self.service,'briefs',None),'content_phase',('brief','on_this_day')),
            (getattr(self.service,'news',None),'content_phase',('cycle',)),
        ):
            for name in names:
                instrumented += self._wrap_service(obj,name,group)
        LOG.info('BEHANC PERF64 installed | bot_methods=%s | stages=%d | voice_video=unchanged',
                 ','.join(self.installed),instrumented)
        return self


def install(service,perf=None):
    return Acceleration64(service,perf).install()
