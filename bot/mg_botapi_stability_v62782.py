"""BEHANC Bot API network diagnostics v6.27.82.

Transparent transport instrumentation, no retry and no message mutation.
Do not log Telegram URLs (URLs contain BOT TOKENS), parameters or IDs.
"""
from __future__ import annotations

from collections import defaultdict, deque
from functools import wraps
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time

VERSION = '6.27.82'
LOGGER = logging.getLogger('media_guard.botapi82')
_ALLOWED = ('send', 'edit', 'delete', 'get', 'set', 'answer', 'stop', 'forward',
            'copy', 'ban', 'unban', 'restrict', 'pin', 'unpin', 'create', 'close',
            'reopen', 'approve', 'decline', 'refund', 'promote', 'leave')
_MUTATING = ('send', 'edit', 'delete', 'answer', 'stop', 'forward', 'copy', 'set',
             'create', 'close', 'reopen', 'approve', 'decline', 'refund', 'ban',
             'unban', 'restrict', 'pin', 'unpin', 'promote', 'leave')
_KNOWN_ERRORS = {
    'ConnectTimeout', 'ReadTimeout', 'WriteTimeout', 'PoolTimeout',
    'ConnectError', 'ReadError', 'WriteError', 'RemoteProtocolError',
    'LocalProtocolError', 'ProxyError', 'NetworkError', 'TimedOut',
    'TimeoutException', 'TransportError', 'TelegramError',
}


def _method(url):
    # NEVER include even part of Telegram Bot API authentication URL in logs.
    tail = str(url).split('?', 1)[0].rsplit('/', 1)[-1]
    if re.fullmatch(r'[A-Za-z]{3,45}', tail) and tail.startswith(_ALLOWED):
        return tail
    return 'other'


def _failure(exc):
    """PTB converts httpx.TimeoutException into telegram.error.TimedOut.

    Inspect exception types only, never the string (may include a URL/token).
    """
    seen = set()
    current = exc
    nodes = []
    for _ in range(8):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        nodes.append(type(current).__name__)
        current = getattr(current, '__cause__', None) or getattr(current, '__context__', None)
    for preferred in ('PoolTimeout', 'ConnectTimeout', 'ReadTimeout', 'WriteTimeout',
                      'ConnectError', 'ReadError', 'WriteError', 'RemoteProtocolError',
                      'ProxyError', 'TimedOut', 'NetworkError'):
        if preferred in nodes:
            return preferred
    for name in nodes:
        if name in _KNOWN_ERRORS:
            return name
    return 'OtherError'


def _is_uncertain(method, failure):
    """Sending/modifying method may have succeeded despite no response."""
    return method.startswith(_MUTATING) and failure in {
        'ReadTimeout', 'ReadError', 'RemoteProtocolError', 'TimedOut',
        'WriteTimeout', 'WriteError', 'NetworkError', 'OtherError',
    }


def _bounded_float(name, fallback, minimum, maximum):
    try:
        v = float(os.environ.get(name, str(fallback)))
        return v if minimum <= v <= maximum else fallback
    except (ValueError, OverflowError):
        return fallback


class TransportTelemetry:
    def __init__(self, log_dir):
        self.out = Path(log_dir) / 'botapi_v62782.json'
        self.started = int(time.time())
        self.records = defaultdict(lambda: {'count': 0, 'failed': 0, 'slow': 0,
                                            'max_ms': 0, 'durations_ms': deque(maxlen=80),
                                            'reasons': defaultdict(int)})
        self.next_write = 0.0
        self.previous_warning = {}
        self.slow_seconds = _bounded_float('MG82_SLOW_SECONDS', 8.0, 2.0, 120.0)

    def record(self, method, elapsed, exc=None):
        if method != 'getUpdates':
            from .loop_metrics import metrics
            metrics.record('botapi', elapsed, exc is not None)
        try:
            elapsed = max(0, min(120000, int(elapsed * 1000)))
            failure = _failure(exc) if exc is not None else None
            bucket = self.records[method]
            bucket['count'] += 1
            bucket['max_ms'] = max(bucket['max_ms'], elapsed)
            bucket['durations_ms'].append(elapsed)
            if failure:
                bucket['failed'] += 1
                bucket['reasons'][failure] += 1
            is_slow = elapsed >= self.slow_seconds * 1000 and method != 'getUpdates'
            if is_slow:
                bucket['slow'] += 1
            if failure or is_slow:
                key = (method, failure or 'slow')
                now = time.monotonic()
                if now - self.previous_warning.get(key, -1e9) > 45:
                    self.previous_warning[key] = now
                    uncertainty = _is_uncertain(method, failure) if failure else False
                    LOGGER.warning('MG82 API | method=%s duration_ms=%d outcome=%s category=%s duplicate_risk=%s',
                                   method, elapsed, 'error' if failure else 'slow',
                                   failure or 'none', int(uncertainty))
            # No snapshot file: it was an fsync on the event loop. /status reads loop_metrics.
        except Exception:
            # Telemetry can never change a request's return/exception.
            LOGGER.debug('MG82 telemetry snapshot failed', exc_info=False)

    def _snapshot(self):
        summary = {}
        for name, value in sorted(self.records.items()):
            arr = sorted(value['durations_ms'])
            summary[name] = {
                'count': value['count'], 'failures': value['failed'],
                'slow': value['slow'], 'max_ms': value['max_ms'],
                'p50_recent_ms': arr[len(arr)//2] if arr else 0,
                'p95_recent_ms': arr[max(0, (len(arr)*95 + 99)//100 - 1)] if arr else 0,
                'categories': dict(sorted(value['reasons'].items()))
            }
        doc = {'version': VERSION, 'started_unix': self.started, 'sampled_unix': int(time.time()),
               'warning': 'No request payload, chat IDs, Bot API URLs or tokens stored.',
               'methods': summary}
        self.out.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix='.mg82_', dir=str(self.out.parent))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as file:
                json.dump(doc, file, ensure_ascii=False, separators=(',', ':'))
                file.flush(); os.fsync(file.fileno())
            os.chmod(temp, 0o600)
            os.replace(temp, self.out)
        finally:
            if os.path.exists(temp): os.unlink(temp)


def install(log_dir):
    """Wrap existing v63 HTTPX monitor rather than replacing it."""
    from telegram.request import HTTPXRequest
    current = HTTPXRequest.do_request
    if getattr(current, '__mg82_installed__', False):
        return False
    telemetry = TransportTelemetry(log_dir)

    @wraps(current)
    async def traced(request, *args, **kwargs):
        url = kwargs.get('url', args[0] if args else '')
        name = _method(url)
        started = time.perf_counter()
        try:
            result = await current(request, *args, **kwargs)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            if type(exc).__name__ != 'CancelledError':
                telemetry.record(name, time.perf_counter()-started, exc)
            raise
        else:
            telemetry.record(name, time.perf_counter()-started)
            return result

    traced.__mg82_installed__ = True
    HTTPXRequest.do_request = traced
    LOGGER.info('MG82 installed | transport diagnostics active | no automatic retries')
    return True
