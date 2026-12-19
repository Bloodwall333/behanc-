"""The one runtime sampler: event-loop lag, handler latency and connector latency.

Loop lag is the drift of a 100 ms scheduled callback (how late the loop ran it).
A watchdog thread captures the loop thread's stack when a tick is more than 1 s
late, so a stall names its culprit. One METRICS line per minute goes to the log;
it is a WARNING only when the loop is above target (p50 3 ms, p95 20 ms).

    from bot.loop_metrics import metrics
    metrics.record('telegraph', seconds, failed=False)
    async with metrics.timed('avatar'): ...
"""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
import functools
import logging
import os
from pathlib import Path
import resource
import sys
import threading
import time
import traceback

LOG = logging.getLogger('behanc.metrics')

PERIOD = 0.1
TARGET_P50 = 0.003
TARGET_P95 = 0.020
STALL_SECONDS = 1.0
CONNECTORS = ('botapi', 'voice_rpc', 'avatar', 'telegraph', 'translator', 'rss', 'ytdlp')


def _pct(values, p):
    if not values:
        return None
    return values[min(len(values) - 1, int(p * (len(values) - 1)))]


class Series:
    __slots__ = ('times', 'count', 'errors', 'max')

    def __init__(self, size=256):
        self.times = deque(maxlen=size)
        self.count = self.errors = 0
        self.max = 0.0

    def add(self, seconds, failed=False):
        self.times.append(seconds)
        self.count += 1
        self.errors += bool(failed)
        if seconds > self.max:
            self.max = seconds

    def summary(self):
        v = sorted(self.times)
        return {'n': self.count, 'errors': self.errors,
                'p50_ms': round(1000 * _pct(v, .5), 1) if v else None,
                'p95_ms': round(1000 * _pct(v, .95), 1) if v else None,
                'max_ms': round(1000 * self.max, 1)}


class LoopMetrics:
    def __init__(self, *, clock=time.monotonic, period=PERIOD):
        self.clock, self.period = clock, period
        self.fine = deque(maxlen=int(60 / period))   # last minute at 100 ms
        self.samples = deque(maxlen=180)             # per-second maxima (older consumers)
        self.minutes = deque(maxlen=60)
        self.handlers: dict[str, Series] = {}
        self.connectors: dict[str, Series] = {}
        self.listeners = []
        self.ticks = 0
        self.beat = self.last_tick = clock()
        self.started = clock()
        self.app = None
        self.updates = 0
        self._loop_ident = None
        self._stop = threading.Event()
        self._thread = None
        self._stalled = False

    # ------------------------------------------------------------ recording
    def add_listener(self, fn):
        """fn(now, lag) once per second: the one beat every watchdog shares."""
        if fn not in self.listeners:
            self.listeners.append(fn)

    def record(self, connector, seconds, failed=False):
        try:
            series = self.connectors.get(connector)
            if series is None:
                if len(self.connectors) >= 64:
                    return
                series = self.connectors[connector] = Series()
            series.add(float(seconds), failed)
        except (TypeError, ValueError):
            pass

    def record_handler(self, name, seconds, failed=False):
        series = self.handlers.get(name)
        if series is None:
            if len(self.handlers) >= 256:
                name = 'other'
                series = self.handlers.get(name)
            if series is None:
                series = self.handlers[name] = Series(128)
        series.add(seconds, failed)

    @asynccontextmanager
    async def timed(self, connector):
        start = time.perf_counter()
        failed = True
        try:
            yield
            failed = False
        finally:
            self.record(connector, time.perf_counter() - start, failed)

    def wrap(self, connector, fn):
        """Decorate an async callable so each call is timed under `connector`."""
        if getattr(fn, '__behanc_metric__', None) == connector:
            return fn

        @functools.wraps(fn)
        async def timed_call(*args, **kwargs):
            start = time.perf_counter()
            failed = True
            try:
                result = await fn(*args, **kwargs)
                failed = False
                return result
            finally:
                self.record(connector, time.perf_counter() - start, failed)
        timed_call.__behanc_metric__ = connector
        return timed_call

    # ------------------------------------------------------------ sampler
    async def run(self):
        self._loop_ident = threading.get_ident()
        if self._thread is None:
            self._thread = threading.Thread(target=self._watch, name='behanc-stall-watch', daemon=True)
            self._thread.start()
        clock, period = self.clock, self.period
        second_max, n = 0.0, 0
        next_minute = clock() + 60
        try:
            while True:
                expected = clock() + period
                await asyncio.sleep(period)
                now = clock()
                lag = now - expected
                if lag < 0:
                    lag = 0.0
                self.fine.append(lag)
                self.beat = now
                if lag > second_max:
                    second_max = lag
                n += 1
                if n >= 10:
                    self.samples.append(second_max)
                    self.last_tick = now
                    self.ticks += 1
                    for fn in tuple(self.listeners):
                        try:
                            fn(now, second_max)
                        except Exception:
                            pass
                    second_max, n = 0.0, 0
                if now >= next_minute:
                    next_minute = now + 60
                    self._minute()
        finally:
            self._stop.set()

    def _watch(self):
        """Stall detector on its own thread: the loop cannot report its own freeze."""
        while not self._stop.wait(0.5):
            age = self.clock() - self.beat
            if age < STALL_SECONDS:
                self._stalled = False
                continue
            if self._stalled:
                continue
            self._stalled = True
            frame = sys._current_frames().get(self._loop_ident)
            stack = ''
            if frame is not None:
                rows = traceback.extract_stack(frame, limit=12)
                stack = ' < '.join(f'{Path(r.filename).name}:{r.lineno}:{r.name}' for r in reversed(rows[-8:]))
            del frame
            if self.clock() - self.started > 90:   # boot-time imports stall once; not an incident
                LOG.warning('LOOP STALL | blocked>%.1fs | stack=%s', age, stack or 'not captured')

    def _minute(self):
        snap = self.snapshot()
        loop = snap['loop']
        self.minutes.append((loop['p50_ms'], loop['p95_ms'], loop['p99_ms'], loop['max_ms']))
        slow = sorted(((k, v) for k, v in snap['handlers'].items() if v['p95_ms']),
                      key=lambda kv: -kv[1]['p95_ms'])[:3]
        conn = ' '.join(f'{k}={v["p50_ms"]}/{v["p95_ms"]}ms' for k, v in snap['connectors'].items() if v['p50_ms'] is not None)
        above = (loop['p50_ms'] or 0) > TARGET_P50 * 1000 or (loop['p95_ms'] or 0) > TARGET_P95 * 1000
        (LOG.warning if above else LOG.info)(
            'METRICS%s | loop p50=%sms p95=%sms p99=%sms max=%sms | updates=%d tasks=%d rss=%sMB | slow=%s | conn %s',
            ' ABOVE TARGET' if above else '', loop['p50_ms'], loop['p95_ms'], loop['p99_ms'], loop['max_ms'],
            self.updates, snap['tasks'], snap['rss_mb'],
            ','.join(f'{k}:{v["p95_ms"]}ms' for k, v in slow) or '-', conn or '-')
        app = self.app
        try:
            if app is not None and app.running and self.clock() - self.started > 100 \
                    and not getattr(getattr(app, 'updater', None), 'running', True):
                LOG.error('METRICS | polling not running while the application is')
        except Exception:
            pass

    # ------------------------------------------------------------ reading
    def loop_percentiles(self):
        v = sorted(self.fine)
        ms = lambda x: round(1000 * x, 2) if x is not None else None
        return {'p50_ms': ms(_pct(v, .5)), 'p95_ms': ms(_pct(v, .95)), 'p99_ms': ms(_pct(v, .99)),
                'max_ms': ms(v[-1]) if v else None, 'n': len(v)}

    def snapshot(self):
        try:
            tasks = len(asyncio.all_tasks())
        except RuntimeError:
            tasks = 0
        rss = None
        try:
            with open('/proc/self/statm') as fh:
                rss = round(int(fh.read().split()[1]) * os.sysconf('SC_PAGE_SIZE') / 2**20, 1)
        except (OSError, ValueError, IndexError):
            rss = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
        loop = self.loop_percentiles()
        return {'loop': loop,
                'targets_ms': {'p50': TARGET_P50 * 1000, 'p95': TARGET_P95 * 1000},
                'handlers': {k: s.summary() for k, s in self.handlers.items()},
                'connectors': {k: s.summary() for k, s in sorted(self.connectors.items())},
                'tasks': tasks, 'rss_mb': rss, 'updates': self.updates,
                'uptime_s': int(self.clock() - self.started), 'pid': os.getpid(),
                # older readers of RuntimeHealth.snapshot()
                'lag_p95_ms': loop['p95_ms'] or 0.0, 'lag_max_ms': loop['max_ms'] or 0.0,
                'rss_peak_mb': round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
                'sample_count': len(self.fine)}

    # ------------------------------------------------------------ handlers
    def instrument(self, app):
        """One timing wrapper per handler callback (replaces perf63 and lag57 wrappers)."""
        from telegram.ext import ApplicationHandlerStop
        self.app = app
        count = 0
        for group in tuple(app.handlers.values()):
            for handler in tuple(group):
                cb = getattr(handler, 'callback', None)
                if cb is None or getattr(cb, '__behanc_timed__', False) or not asyncio.iscoroutinefunction(cb):
                    continue
                if type(handler).__name__ == 'ConversationHandler':
                    continue
                cmds = getattr(handler, 'commands', None)
                if cmds:
                    name = '/' + sorted(map(str, cmds))[0]
                else:
                    name = type(handler).__name__.replace('Handler', '').lower() + ':' + \
                        getattr(cb, '__qualname__', getattr(cb, '__name__', 'cb')).split('.<locals>')[0][-40:]

                def make(original, label):
                    @functools.wraps(original)
                    async def timed_handler(update, context):
                        start = time.perf_counter()
                        failed = False
                        try:
                            return await original(update, context)
                        except ApplicationHandlerStop:
                            raise
                        except BaseException:
                            failed = True
                            raise
                        finally:
                            self.record_handler(label, time.perf_counter() - start, failed)
                    timed_handler.__behanc_timed__ = True
                    return timed_handler
                try:
                    handler.callback = make(cb, name)
                    count += 1
                except (AttributeError, TypeError):
                    continue
        return count


metrics = LoopMetrics()


def _host_connector(host):
    host = (host or '').lower()
    if host.endswith('telegra.ph'):
        return 'telegraph'
    if 'mymemory' in host or host.startswith('translate.'):
        return 'translator_http'
    return None


def install_connectors():
    """Time the connectors at their single choke points (idempotent).

    Bot API: mg_botapi_stability_v62782 (HTTPXRequest.do_request). Avatar and
    yt-dlp: decorated at their definitions. Here: Telegraph (any httpx client),
    translator, RSS and voice RPC.
    """
    try:
        import httpx
        send = httpx.AsyncClient.send
        if not getattr(send, '__behanc_metric__', None):
            @functools.wraps(send)
            async def timed_send(client, request, *args, **kwargs):
                name = _host_connector(request.url.host)
                if name is None:
                    return await send(client, request, *args, **kwargs)
                start = time.perf_counter()
                failed = True
                try:
                    response = await send(client, request, *args, **kwargs)
                    failed = response.status_code >= 500
                    return response
                finally:
                    metrics.record(name, time.perf_counter() - start, failed)
            timed_send.__behanc_metric__ = 'http'
            httpx.AsyncClient.send = timed_send
    except ImportError:
        pass
    for module, owner, attr, name in (('bot.translation', 'Translator', 'to_pt', 'translator'),
                                      ('bot.news', 'News', 'fetch_one', 'rss'),
                                      ('bot.voice_process', 'VoiceProcessDriver', '_behanc_rpc_transaction', 'voice_rpc')):
        try:
            cls = getattr(sys.modules.get(module) or __import__(module, fromlist=[owner]), owner)
            fn = getattr(cls, attr)
            setattr(cls, attr, metrics.wrap(name, fn))
        except (ImportError, AttributeError) as exc:
            LOG.debug('connector %s not timed: %s', name, type(exc).__name__)
