"""Lightweight, source-scoped RSS circuit breaker and runtime diagnostics.

Integrates into existing services, without creating another polling or MTProto
client, touching sessions, or replacing the TaskSupervisor / RuntimeHealth.
"""
from __future__ import annotations
import asyncio
from collections import defaultdict
import importlib.util
import logging
import os
import random
import re
import time
from urllib.parse import urlsplit

LOG = logging.getLogger('media_guard.recovery_v6269')


def is_feed(url):
    try:
        p = urlsplit(str(url))
        if p.scheme != 'https':
            return False
        host = (p.hostname or '').lower()
        path = p.path.lower().rstrip('/')
        if host in ('www.theguardian.com', 'theguardian.com'):
            return path.endswith('/rss')
        if host in ('www.nasa.gov', 'nasa.gov'):
            return path.endswith('/feed') or path.endswith('.xml')
    except (ValueError, TypeError):
        pass
    return False


def is_valid_feed(raw):
    if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > 3_000_000:
        return False
    # A DTD is only legal before the root element. NASA's articles quote "<!DOCTYPE html" inside CDATA.
    root_at = re.search(rb'<(?:[\w.-]+:)?(?:rss|feed|rdf)[\s>]', raw, re.I)
    if b'<!DOCTYPE' in raw[:root_at.start() if root_at else None].upper():
        return False
    try:
        from defusedxml import ElementTree as ET
    except ImportError:
        from xml.etree import ElementTree as ET
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError):
        return False
    tag = str(root.tag).split('}')[-1].lower()
    return tag in ('rss', 'feed', 'rdf')


class FeedGuard:
    def __init__(self, delegate, clock=time.monotonic):
        self.delegate = delegate
        self.clock = clock
        self.failures = defaultdict(int)
        self.open_until = {}
        self.last_log = defaultdict(float)

    async def __call__(self, url, *args, **kwargs):
        if not is_feed(url):
            return await self.delegate(url, *args, **kwargs)
        key = urlsplit(str(url)).netloc.lower() + urlsplit(str(url)).path
        now = self.clock()
        if now < self.open_until.get(key, 0):
            from .web import SourceUnavailable
            raise SourceUnavailable('RSS circuit breaker cooling down')
        try:
            answer = await self.delegate(url, *args, **kwargs)
            raw = answer[0]
            status = answer[2]
            if int(status) == 304:           # unchanged since the last read: a success without a body
                pass
            elif not 200 <= int(status) < 300 or not await asyncio.to_thread(is_valid_feed, raw):
                raise ValueError('RSS source returned invalid XML or unexpected HTTP status')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failures[key] += 1
            count = self.failures[key]
            # First miss: a modest delay. Subsequent failures cap at 30 minutes.
            delay = min(1800, 30 * 2 ** min(6, count - 1))
            delay += random.uniform(0, min(30, delay / 5))
            self.open_until[key] = self.clock() + delay
            if count == 1 or self.clock() - self.last_log[key] >= 180:
                LOG.debug('RSS SOURCE | provider=%s | category=%s | failures=%d | cooldown=%.0fs',
                            urlsplit(str(url)).hostname, type(exc).__name__, count, delay)
                self.last_log[key] = self.clock()
            raise
        self.failures.pop(key, None)
        self.open_until.pop(key, None)
        return answer


def install(service):
    if getattr(service, '_recovery_v6269', False):
        return
    service._recovery_v6269 = True
    web = getattr(service, 'web', None)
    if web is not None and callable(getattr(web, 'bytes', None)):
        guard = FeedGuard(web.bytes)
        web.bytes = guard
        service._rss_guard_v6269 = guard
        LOG.info('RSS source-scoped circuit breaker enabled')
    if importlib.util.find_spec('tgcrypto') is not None:
        try:
            import tgcrypto
            LOG.info('MTProto diagnostic | tgcrypto=importable | interpreter=%s', os.path.basename(os.sys.executable))
        except (ImportError, OSError) as exc:
            LOG.warning('MTProto diagnostic | tgcrypto load failed (%s), native acceleration disabled', type(exc).__name__)
    else:
        LOG.warning('MTProto diagnostic | tgcrypto not installed in active Python; check venv compatibility')
    LOG.info('Existing TaskSupervisor and polling retained; no duplicate session or updater started')
