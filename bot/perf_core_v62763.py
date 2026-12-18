"""BEHANC Performance Core 6.27.63: global, read-only timing instrumentation.

Monitors ALL normal PTB handlers, selected async service boundaries, Bot API
HTTPXRequest calls and event-loop lag. Does not change outcomes or scheduling.
No message contents, chat IDs, usernames, URLs, tokens, keys, SQL or media bytes
are persisted. Privacy-first, bounded memory, bounded output, no new credentials.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from functools import wraps
import inspect
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time

LOG = logging.getLogger('media_guard.perf_core_v62763')
VERSION = '6.27.63'
_MAX_LABELS = 180
_MAX_SAMPLES = 128
_API_PREFIXES = ('get', 'send', 'edit', 'delete', 'answer', 'set', 'create', 'stop',
                 'forward', 'copy', 'pin', 'unpin', 'ban', 'unban', 'restrict',
                 'approve', 'decline', 'refund', 'leave', 'promote', 'close',
                 'reopen', 'export', 'logOut', 'remove', 'replace')


def _on(name, default='1'):
    return os.environ.get(name, default).strip().lower() not in ('0', 'false', 'off', 'no')


def _safe_label(name):
    value = re.sub(r'[^a-zA-Z0-9_./:-]', '_', str(name))[:65]
    return value or 'unknown'


def _api_label(url):
    # NEVER log the URL: /botTOKEN/getMe contains the authentication token.
    name = str(url).split('?', 1)[0].rsplit('/', 1)[-1]
    if (len(name) < 3 or len(name) > 48 or not re.fullmatch(r'[A-Za-z]+', name)
            or not name.startswith(_API_PREFIXES)):
        return 'other'
    return _safe_label(name)


def _pct(sorted_values, fraction):
    if not sorted_values:
        return 0.0
    return sorted_values[max(0, min(len(sorted_values) - 1,
                                    int((len(sorted_values) - 1) * fraction + 0.99999)))]


class _Metric:
    __slots__ = ('times', 'total', 'errors', 'max_s', 'last_slow')

    def __init__(self):
        self.times = deque(maxlen=_MAX_SAMPLES)
        self.total = 0
        self.errors = 0
        self.max_s = 0.0
        self.last_slow = 0.0


class PerfCore:
    def __init__(self, log_dir):
        self.log_dir = Path(log_dir)
        self.data = {}
        self.count = 0
        self.enabled = _on('MG_PERF63_ENABLED')
        self.slow_s = 2.0
        self.instrumented_handlers = 0
        self.instrumented_services = 0
        self.transport_active = False
        self._shutdown = False
        self.snapshot_file = self.log_dir / 'perf_core_v62763.json'

    # Network-bound work (uploads, translation, news publishing) is slow by
    # nature on a tablet link; only warn well past normal.
    _NET_SLOW = (('telegram', 'send', 8.0), ('telegram', 'edit', 6.0), ('translator', '', 10.0),
                 ('automation', 'publish', 12.0), ('rss', '', 10.0))

    def _slow_for(self, k):
        for layer, prefix, limit in self._NET_SLOW:
            if k[0] == layer and k[1].startswith(prefix):
                return max(self.slow_s, limit)
        return self.slow_s

    def record(self, layer, key, elapsed, failed=False):
        if not self.enabled:
            return
        try:
            elapsed = float(elapsed)
            if elapsed < 0 or elapsed > 86400 or not (elapsed < float('inf')):
                return
            label = _safe_label(key)
            k = (_safe_label(layer), label)
            if k not in self.data:
                if len(self.data) >= _MAX_LABELS:
                    k = (_safe_label(layer), 'other')
                if k not in self.data:
                    if len(self.data) >= _MAX_LABELS + 12:
                        return
                    self.data[k] = _Metric()
            metric = self.data[k]
            metric.times.append(round(elapsed, 4))
            metric.total += 1
            metric.errors += bool(failed)
            metric.max_s = max(metric.max_s, elapsed)
            self.count += 1
            now = time.monotonic()
            if (k != ('telegram', 'getUpdates') or failed) and elapsed >= self._slow_for(k) and now - metric.last_slow >= 70:
                metric.last_slow = now
                LOG.warning('SLOW %s/%s | ms=%d | failed=%s', k[0], k[1],
                            int(elapsed * 1000), int(bool(failed)))
        except (TypeError, ValueError, OverflowError, RuntimeError):
            # Metrics must NEVER disrupt real commands.
            return

    @staticmethod
    def _handler_name(handler):
        try:
            commands = getattr(handler, 'commands', None)
            if commands:
                return 'cmd_' + _safe_label(sorted(map(str, commands))[0])
            cb = getattr(handler, 'callback', None)
            name = getattr(cb, '__qualname__', getattr(cb, '__name__', 'callback'))
            return _safe_label(type(handler).__name__ + '_' + name)
        except (TypeError, AttributeError):
            return 'handler'

    def _wrap_callback(self, handler):
        original = getattr(handler, 'callback', None)
        if not inspect.iscoroutinefunction(original):
            return False
        if getattr(original, '__mg_perf63_wrapped__', False):
            return False
        name = self._handler_name(handler)

        @wraps(original)
        async def tracked(*args, **kwargs):
            started = time.perf_counter()
            failed = False
            try:
                return await original(*args, **kwargs)
            except BaseException as exc:
                # ApplicationHandlerStop is NORMAL flow for priority handlers.
                failed = type(exc).__name__ not in ('ApplicationHandlerStop', 'CancelledError')
                raise
            finally:
                self.record('handler', name, time.perf_counter() - started, failed)

        tracked.__mg_perf63_wrapped__ = True
        try:
            handler.callback = tracked
        except (AttributeError, TypeError):
            return False
        return True

    def _wrap_services(self, instance, label, names):
        if instance is None:
            return
        for name in names:
            fn = getattr(instance, name, None)
            if not inspect.iscoroutinefunction(fn) or getattr(fn, '__mg_perf63_wrapped__', False):
                continue

            @wraps(fn)
            async def tracked(*args, __fn=fn, __name=name, **kwargs):
                started = time.perf_counter()
                failed = False
                try:
                    return await __fn(*args, **kwargs)
                except BaseException as exc:
                    failed = not isinstance(exc, asyncio.CancelledError)
                    raise
                finally:
                    self.record(label, __name, time.perf_counter()-started, failed)

            tracked.__mg_perf63_wrapped__ = True
            try:
                setattr(instance, name, tracked)
                self.instrumented_services += 1
            except (AttributeError, TypeError):
                continue

    def _wrap_transport(self):
        if not _on('MG_PERF63_API_TIMINGS'):
            return
        try:
            from telegram.request import HTTPXRequest
            original = HTTPXRequest.do_request
            if getattr(original, '__mg_perf63_wrapped__', False):
                self.transport_active = True
                return

            @wraps(original)
            async def traced_request(request, *args, **kwargs):
                # URL is read ONLY to extract an allowlisted method name.
                url = kwargs.get('url', args[0] if args else '')
                method = _api_label(url)
                started = time.perf_counter()
                failed = False
                try:
                    return await original(request, *args, **kwargs)
                except BaseException as exc:
                    failed = not isinstance(exc, asyncio.CancelledError)
                    raise
                finally:
                    self.record('telegram', method, time.perf_counter()-started, failed)

            traced_request.__mg_perf63_wrapped__ = True
            HTTPXRequest.do_request = traced_request
            self.transport_active = True
        except (ImportError, AttributeError, TypeError) as exc:
            LOG.warning('API measurement not installed | reason=%s', type(exc).__name__)

    def install(self, app, service):
        if not self.enabled:
            LOG.info('PERF63 disabled by MG_PERF63_ENABLED=0')
            return self
        # Does not change priority groups, ordering, filters or block semantics.
        # ConversationHandlers themselves are excluded; their child handlers are
        # left intact rather than risk changing state transitions.
        for group_handlers in tuple(app.handlers.values()):
            for handler in tuple(group_handlers):
                if type(handler).__name__ == 'ConversationHandler':
                    continue
                self.instrumented_handlers += self._wrap_callback(handler)
        self._wrap_services(getattr(service, 'db', None), 'sqlite',
                            ('query', 'execute', 'executemany', 'group', 'due', 'enqueue',
                             'finish', 'retry', 'maintenance', 'is_exempt'))
        self._wrap_services(getattr(service, 'web', None), 'web',
                            ('json', 'text', 'bytes', 'get', 'fetch', 'download'))
        self._wrap_services(getattr(service, 'translator', None), 'translator',
                            ('to_pt', 'translate_part'))
        self._wrap_services(getattr(service, 'automation', None), 'automation',
                            ('publish',))
        self._wrap_services(getattr(service, 'screen', None), 'screen_control',
                            ('start', 'stop'))
        self._wrap_services(getattr(service, 'music', None), 'music_control',
                            ('request', 'enqueue'))
        self._wrap_transport()
        LOG.info('PERF63 global installed | handlers=%d | async_methods=%d | api=%s | audio_fps=unchanged',
                 self.instrumented_handlers, self.instrumented_services, self.transport_active)
        return self

    def snapshot(self):
        metrics = []
        for (layer, label), m in self.data.items():
            sorted_times = sorted(m.times)
            metrics.append({
                'layer': layer, 'name': label, 'count_total': m.total,
                'errors_total': m.errors,
                'p50_ms_recent': int(_pct(sorted_times, .5) * 1000),
                'p95_ms_recent': int(_pct(sorted_times, .95) * 1000),
                'max_ms_total': int(m.max_s * 1000),
            })
        metrics.sort(key=lambda x: (-x['p95_ms_recent'], -x['count_total']))
        return {'version': VERSION, 'sampled_at': int(time.time()),
                'handlers_instrumented': self.instrumented_handlers,
                'async_methods_instrumented': self.instrumented_services,
                'telegram_api_instrumented': self.transport_active,
                'events_total': self.count,
                'metrics': metrics}

    def _write_snapshot(self, data):
        self.log_dir.mkdir(parents=True, exist_ok=True)
        # Do not follow a symlink controlled by another process.
        if self.snapshot_file.is_symlink():
            raise OSError('Snapshot path is symlink')
        fd, temp = tempfile.mkstemp(prefix='.perf63_', suffix='.tmp', dir=self.log_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf8') as f:
                json.dump(data, f, separators=(',', ':'), ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(temp, 0o600)
            os.replace(temp, self.snapshot_file)
        finally:
            if os.path.lexists(temp):
                os.unlink(temp)

    async def run(self):
        """2-second event-loop heartbeat, 60-second bounded metrics snapshot."""
        if not self.enabled:
            return
        loop = asyncio.get_running_loop()
        last_emit = loop.time()
        last_sample = loop.time()
        max_lag = 0.0
        try:
            while True:
                await asyncio.sleep(2)
                now = loop.time()
                lag = max(0., now - last_sample - 2.)
                last_sample = now
                max_lag = max(max_lag, lag)
                if now - last_emit >= 60:
                    self.record('runtime', 'loop_lag_60s', max_lag, False)
                    max_lag = 0.0
                    last_emit = now
                    snap = self.snapshot()
                    try:
                        await asyncio.to_thread(self._write_snapshot, snap)
                    except OSError as exc:
                        LOG.warning('PERF63 snapshot unavailable: %s', type(exc).__name__)
                    LOG.info('PERF63 | events=%d | kinds=%d | tracked_handlers=%d',
                             self.count, len(self.data), self.instrumented_handlers)
        except asyncio.CancelledError:
            # Snapshot on normal stop without blocking critical shutdown.
            try:
                await asyncio.to_thread(self._write_snapshot, self.snapshot())
            except (OSError, RuntimeError):
                pass
            raise
