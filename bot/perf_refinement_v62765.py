"""BEHANC v6.27.65 — exact visual memoization and safe music URL singleflight.

The module does not change Telegram send retry, voice transport, codecs, quality,
permissions, databases, or message contents. Cache lives only in RAM.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import is_dataclass, replace
from functools import wraps
import hashlib
import json
import logging
import os
import time

LOG = logging.getLogger('media_guard.perf_refinement_v62765')
VERSION = '6.27.65'


def flag(name, default='1'):
    return os.environ.get(name, default).strip().lower() not in ('0', 'false', 'no', 'off')


class ExactRankingCache:
    """Caches exact JPEG bytes only if *all* ranking inputs are unchanged."""
    def __init__(self, ttl=180, slots=4, limit_bytes=6_000_000):
        self.ttl = min(max(int(ttl), 0), 600)
        self.slots = min(max(int(slots), 1), 12)
        self.limit_bytes = min(max(int(limit_bytes), 2_000_000), 20_000_000)
        self._entries = OrderedDict()
        self._used = 0

    @staticmethod
    def fingerprint(chat_id, rows, avatars, group_title, assets=None):
        if not isinstance(chat_id, int):
            return None
        # The rendering function reads only these fields. A changed XP,
        # message count, avatar, name, username or order changes this key.
        fields = ('user_id', 'name', 'username', 'messages', 'xp')
        items = []
        for row in list(rows)[:10]:
            if not isinstance(row, dict):
                return None
            clean = []
            for name in fields:
                value = row.get(name)
                if value is not None and not isinstance(value, (str, int, float, bool)):
                    return None
                clean.append(value)
            uid = row.get('user_id')
            raw = avatars.get(uid)
            if raw is not None and not isinstance(raw, bytes):
                return None
            img_hash = hashlib.sha256(raw).hexdigest() if raw else '-'
            items.append([*clean, img_hash])
        try:
            data = json.dumps([chat_id, str(group_title), items, assets],
                              ensure_ascii=True, separators=(',', ':'), sort_keys=True).encode()
            return hashlib.sha256(data).digest()
        except (TypeError, ValueError):
            return None

    def get(self, fingerprint):
        if not fingerprint or not self.ttl:
            return None
        value = self._entries.get(fingerprint)
        if not value:
            return None
        until, image = value
        if until <= time.monotonic():
            self._used -= len(image)
            del self._entries[fingerprint]
            return None
        self._entries.move_to_end(fingerprint)
        return image

    def put(self, fingerprint, image):
        if not fingerprint or not self.ttl or not isinstance(image, bytes):
            return False
        if not image.startswith(b'\xff\xd8\xff') or not 2048 <= len(image) <= 2_000_000:
            return False
        previous = self._entries.pop(fingerprint, None)
        if previous:
            self._used -= len(previous[1])
        self._entries[fingerprint] = (time.monotonic() + self.ttl, image)
        self._used += len(image)
        while len(self._entries) > self.slots or self._used > self.limit_bytes:
            _, (_, evicted) = self._entries.popitem(last=False)
            self._used -= len(evicted)
        return fingerprint in self._entries


RANKING_CACHE = ExactRankingCache()


def _perf_record(perf, name, elapsed=0, error=False):
    fn = getattr(perf, 'record', None)
    if fn is not None:
        try:
            fn('refine65', name, max(0., float(elapsed)), error)
        except Exception:
            pass


class LinkLookupCache:
    """Positive metadata cache for permitted music links, with singleflight.

    Lookup failures and timeouts are never cached. The requester ID is always
    rewritten on returned frozen Track copies, not inherited from the cache.
    """
    def __init__(self, perf=None, ttl=180, capacity=32):
        self.perf = perf
        self.ttl = min(max(int(ttl), 0), 600)
        self.capacity = min(max(int(capacity), 1), 128)
        self.cache = OrderedDict()
        self.pending = {}

    @staticmethod
    def key(query):
        if not isinstance(query, str) or not query.strip().startswith(('http://', 'https://')):
            return None
        # The original MusicMedia.lookup performs the full source validation.
        # The fast cache does not allow arbitrary non-HTTPS URLs or providers.
        try:
            from .music_media import source_query
            allowed = source_query(query.strip())
            return allowed if allowed.startswith('https://') else None
        except (ValueError, TypeError):
            return None

    @staticmethod
    def with_requester(track, requester):
        if not is_dataclass(track) or not hasattr(track, 'requester'):
            return None
        try:
            return replace(track, requester=requester)
        except (TypeError, ValueError):
            return None

    async def lookup(self, original, query, requester=0):
        key = self.key(query) if self.ttl else None
        if key is None:
            started = time.perf_counter()
            try:
                return await original(query, requester)
            finally:
                _perf_record(self.perf, 'other_lookup', time.perf_counter()-started)
        # The limits of MusicMedia are included in the key, because one bot
        # may have more than one configured MusicMedia instance.
        started = time.perf_counter()
        row = self.cache.get(key)
        if row is not None:
            expires, data = row
            if expires > time.monotonic():
                copy = self.with_requester(data, requester)
                if copy is not None:
                    self.cache.move_to_end(key)
                    _perf_record(self.perf, 'music_url_hit', time.perf_counter()-started)
                    return copy
            else:
                self.cache.pop(key, None)
        task = self.pending.get(key)
        join = task is not None
        if task is None:
            # Preserve original query and first requester. We only cache a
            # successful result and the original lookup retains its timeout.
            task = asyncio.create_task(original(query, requester), name='mg65_music_metadata')
            self.pending[key] = task
            def complete(done):
                if self.pending.get(key) is done:
                    self.pending.pop(key, None)
                if not done.cancelled():
                    try: done.exception()  # consume exception after all callers cancel
                    except Exception: pass
            task.add_done_callback(complete)
        try:
            result = await asyncio.shield(task)
            copy = self.with_requester(result, requester)
            if copy is None:
                return result if not join else await original(query, requester)
            if self.ttl:
                self.cache[key] = (time.monotonic()+self.ttl, result)
                self.cache.move_to_end(key)
                while len(self.cache) > self.capacity:
                    self.cache.popitem(last=False)
            return copy
        except asyncio.CancelledError:
            raise
        except BaseException:
            _perf_record(self.perf, 'music_url_error', time.perf_counter()-started, True)
            raise
        finally:
            _perf_record(self.perf, 'music_url_join' if join else 'music_url_provider', time.perf_counter()-started)


def install(service, perf=None):
    """Wrap only the existing MusicMedia instance; no new voice session."""
    if not flag('MG_REFINE65_ENABLED'):
        LOG.info('PERF65 disabled by environment')
        return None
    # The route already imports RANKING_CACHE. Expose perf recorder without
    # requiring global state in renderer functions.
    try:
        setattr(service, '_mg65_perf', perf)
    except (AttributeError, TypeError):
        pass
    if not flag('MG_REFINE65_MUSIC_URL_CACHE'):
        return None
    media = getattr(getattr(service, 'music', None), 'media', None)
    original = getattr(media, 'lookup', None)
    if not asyncio.iscoroutinefunction(original) or getattr(original, '__mg65_wrapped__', False):
        return None
    cache = LinkLookupCache(perf=perf)
    @wraps(original)
    async def wrapped(query, requester=0):
        return await cache.lookup(original, query, requester)
    wrapped.__mg65_wrapped__ = True
    media.lookup = wrapped
    LOG.info('BEHANC PERF65 enabled | ranking=exact_data_only | music_url=positive_singleflight | voice=unchanged')
    return cache
