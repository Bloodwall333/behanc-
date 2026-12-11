"""Optional SearXNG health-gated public research provider for MediaGuard V5.7.6.

No API key, proxy/captcha bypass, automatic host switching, hidden retries or
background polling. Only check the configured public HTTPS endpoint while
handling a search that can benefit from it. Server errors never stop other
indexes, and rate-limits yield explicit cooldowns.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timezone
import html
import logging
import math
import time
from urllib.parse import urlencode

from .dork_sources_v575 import KeylessResearchEngine, configured_searxng, parse_searxng

LOG = logging.getLogger('media_guard.research.searxng')

# The optional provider gets a tighter deadline than the main research budget.
SEARX_TIMEOUT = 9
GOOD_INTERVAL = 45  # seconds between successful public-instance requests
DEFAULT_BACKOFF = {403: 1800, 429: 900, 500: 180, 502: 180, 503: 180, 504: 180}


def http_error_code(exc):
    """Read HTTP status from httpx and compatible safe network exceptions."""
    response = getattr(exc, 'response', None)
    value = getattr(response, 'status_code', None)
    if value is None:
        value = getattr(exc, 'status_code', None)
    try:
        value = int(value)
    except (ValueError, TypeError):
        return None
    return value if 100 <= value <= 599 else None


def retry_after_seconds(exc):
    """Respect a bounded numeric Retry-After response header, if supplied."""
    response = getattr(exc, 'response', None)
    headers = getattr(response, 'headers', None)
    try:
        value = headers.get('retry-after', '') if headers else ''
        if isinstance(value, str) and value.isdecimal():
            return min(86400, int(value))
    except (TypeError, ValueError, AttributeError):
        pass
    return 0


def state_for_error(exc):
    """Never disclose raw server responses, internal URLs or secrets in Telegram."""
    code = http_error_code(exc)
    if code == 429:
        return 'Rate limited', 'HTTP 429', max(900, retry_after_seconds(exc))
    if code == 403:
        return 'Forbidden', 'HTTP 403', max(1800, retry_after_seconds(exc))
    if code is not None:
        return 'Unavailable', f'HTTP {code}', max(DEFAULT_BACKOFF.get(code, 120), retry_after_seconds(exc))
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return 'Timed out', 'Timeout', 180
    if isinstance(exc, (ValueError, UnicodeError, TypeError, KeyError)):
        return 'Invalid JSON', 'Invalid response', 600
    return 'Unavailable', 'Network error', 180


def minutes(seconds):
    if seconds <= 0:
        return 'now'
    if seconds < 60:
        return f'{math.ceil(seconds)}s'
    return f'{math.ceil(seconds / 60)}m'


class OptionalSearxEngine(KeylessResearchEngine):
    """Preserves all V5.7.5 modes while isolating SearXNG availability.

    The first relevant research after startup/cooldown performs a normal JSON
    request. HTTP 403/429, invalid JSON, timeout or other failure suspends only
    this optional provider. SearXNG results enter the usual rank/dedupe path.
    """
    def __init__(self, web, **kwargs):
        super().__init__(web, **kwargs)
        self._searx_lock = asyncio.Lock()
        self._searx_next = 0.0
        self._searx_last_label = 'Not checked' if self._searxng_base else 'Disabled'
        self._searx_last_detail = 'Pending first eligible search' if self._searxng_base else 'No public HTTPS instance configured'
        self._searx_last_time = ''
        self._searx_returned = 0
        self._searx_check_count = 0
        self._searx_run = ContextVar(f'searxng_run_{id(self)}', default=None)

    @property
    def searxng_base(self):
        return self._searxng_base

    def health_summary(self):
        if not self._searxng_base:
            return 'Disabled (no SEARXNG_URL configured)'
        label = self._searx_last_label
        detail = self._searx_last_detail
        remain = max(0, self._searx_next - time.monotonic())
        if label in ('Rate limited', 'Forbidden', 'Unavailable', 'Timed out', 'Invalid JSON'):
            return f'{label} · {detail} · next check in {minutes(remain)}'
        if label == 'Online':
            wait = f' · next eligible check in {minutes(remain)}' if remain > 0 else ''
            return f'Online · last response {self._searx_returned} hits{wait}'
        return 'Configured · waiting for first eligible search'

    def last_checked(self):
        return self._searx_last_time or 'Not checked yet'

    async def _provider(self, key, query):
        if key != 'searxng':
            return await super()._provider(key, query)
        note = self._searx_run.get()
        if not self._searxng_base:
            if note is not None:
                note['state'] = 'Disabled'
            return []
        async with self._searx_lock:
            remain = self._searx_next - time.monotonic()
            if remain > 0:
                if note is not None:
                    note['state'] = 'Skipped'
                    note['detail'] = self._searx_last_detail
                    note['reason'] = (f'{self._searx_last_label} {self._searx_last_detail}; '
                                      f'next check in {minutes(remain)}')
                    note['blocked'] = self._searx_last_label != 'Online'
                return []
            try:
                raw = await asyncio.wait_for(self._json(self._searxng_base+'/search?'+urlencode({
                    'q': query, 'format': 'json', 'pageno': 1
                })), timeout=SEARX_TIMEOUT)
                if not isinstance(raw, dict) or not isinstance(raw.get('results'), list):
                    raise ValueError('Malformed SearXNG response')
                # Some public instances return HTML/anti-bot blocks with HTTP 200.
                rows = parse_searxng({'results': [v for v in raw['results'][:30] if isinstance(v, dict)]})
                self._searx_last_label = 'Online'
                self._searx_last_detail = 'HTTP 200 · valid JSON'
                self._searx_returned = len(rows)
                self._searx_last_time = datetime.now(timezone.utc).strftime('%d %b %Y, %H:%M UTC')
                self._searx_next = time.monotonic() + GOOD_INTERVAL
                self._searx_check_count += 1
                if note is not None:
                    note['state'] = 'Online'
                    note['results'] = len(rows)
                return rows
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                label, detail, cooldown = state_for_error(exc)
                self._searx_last_label = label
                self._searx_last_detail = detail
                self._searx_last_time = datetime.now(timezone.utc).strftime('%d %b %Y, %H:%M UTC')
                self._searx_next = time.monotonic() + cooldown
                self._searx_returned = 0
                self._searx_check_count += 1
                LOG.info('Optional SearXNG unavailable: %s (cooldown %ds)', detail, cooldown)
                if note is not None:
                    note['state'] = label
                    note['detail'] = detail
                    note['reason'] = f'{detail} (optional; paused {minutes(cooldown)})'
                    note['blocked'] = True
                return []

    async def research(self, query, mode='web', depth='standard'):
        note = {}
        token = self._searx_run.set(note)
        try:
            # All ordinary providers remain independently scheduled by V5.7.5.
            bundle = await super().research(query, mode, depth)
        finally:
            self._searx_run.reset(token)
        if note.get('blocked'):
            reason = str(note['reason'])[:95]
            # Existing V5.7.4 page renderer already presents bundle.failed to the
            # user on page 1. No global monkeypatch or unrelated UI replacement.
            existing = tuple(f for f in bundle.failed if f != 'searxng')
            bundle = replace(bundle, failed=(f'SearXNG {reason}',) + existing)
        return bundle


def status_html(engine):
    return html.escape(engine.health_summary(), quote=False)
