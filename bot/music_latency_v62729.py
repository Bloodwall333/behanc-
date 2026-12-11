"""Media Guard: bounded metadata lookups and artwork outside the asyncio loop.

No changes to PyTgCalls, NTgCalls, codecs, audio bitrate or streaming processes.
Installed after optional collection/name-search wrappers (6.27.22).
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import replace
import io
import logging
import os
from pathlib import Path
import time

LOG = logging.getLogger('media_guard.music_latency_v62729')
_INSTALLED = False


def _setting(name: str, default: int, low: int, high: int) -> int:
    try:
        val = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, val))


def _render_artwork(raw: bytes | None, folder: Path):
    """Only PIL and blocking file I/O run here, never the Telegram event loop."""
    from PIL import Image, ImageDraw, ImageOps
    canvas = None
    if raw:
        try:
            with Image.open(io.BytesIO(raw)) as image:
                if max(image.size) > 4096 or image.width * image.height > 12_000_000:
                    raise ValueError('Artwork dimensions exceed resource limits')
                image.verify()
            with Image.open(io.BytesIO(raw)) as image:
                canvas = ImageOps.fit(image.convert('RGB'), (900, 900), method=Image.Resampling.LANCZOS)
        except (ValueError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
            LOG.debug('Artwork decoded with fallback: %s', type(exc).__name__)
    if canvas is None:
        canvas = Image.new('RGB', (900, 900), (18, 21, 29))
        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle((110, 110, 790, 790), radius=72, outline=(96, 116, 153), width=5)
        draw.text((165, 360), 'MEDIA GUARD', fill=(235, 239, 246))
        draw.text((165, 415), 'AUDIO SESSION', fill=(149, 174, 218))
    folder.mkdir(parents=True, exist_ok=True)
    large = folder / 'cover.jpg'
    canvas.save(large, 'JPEG', quality=88, optimize=True)
    mini = canvas.resize((320, 320), Image.Resampling.LANCZOS)
    thumbnail = folder / 'thumbnail.jpg'
    mini.save(thumbnail, 'JPEG', quality=80, optimize=True)
    if thumbnail.stat().st_size >= 195_000:
        mini.save(thumbnail, 'JPEG', quality=65, optimize=True)
    return large, thumbnail


def install() -> bool:
    """Patch existing MusicMedia instances through their class after other wrappers."""
    from .music_media import MusicMedia, MusicError
    global _INSTALLED
    if _INSTALLED or getattr(MusicMedia.lookup, '_mg62729', False):
        return False

    previous = MusicMedia.lookup
    semaphore = asyncio.Semaphore(_setting('MG_MUSIC_LOOKUP_CONCURRENCY', 1, 1, 2))
    cache: OrderedDict[tuple, tuple[float, object]] = OrderedDict()
    cache_ttl = _setting('MG_MUSIC_METADATA_CACHE_SECONDS', 600, 0, 600)
    budget = _setting('MG_MUSIC_TOTAL_LOOKUP_TIMEOUT', 28, 12, 45)
    queue_budget = _setting('MG_MUSIC_LOOKUP_QUEUE_SECONDS', 2, 1, 8)

    async def stable_lookup(self, query, requester=0):
        started = time.monotonic()
        key = None
        if isinstance(query, str) and query.strip():
            value = query.strip()
            # Preserve the case of URL video IDs; normalize human search terms only.
            token = 'url:' + value if value.startswith(('https://', 'http://')) else 'name:' + value.casefold()
            key = (token, self.max_duration, self.max_bytes)
            saved = cache.get(key)
            if saved and saved[0] > started:
                cache.move_to_end(key)
                LOG.info('MG29 METADATA | cache=hit elapsed_ms=%d', int((time.monotonic()-started)*1000))
                return replace(saved[1], requester=requester)
            if saved:
                cache.pop(key, None)
        try:
            await asyncio.wait_for(semaphore.acquire(), queue_budget)
        except asyncio.TimeoutError as exc:
            LOG.warning('MG29 METADATA | overloaded=1 queue_wait_s=%d', queue_budget)
            raise MusicError('A pesquisa musical está ocupada. Tente novamente em alguns segundos.') from exc
        try:
            # Check again after waiting for another lookup; only successful tracks are cached.
            if key:
                saved = cache.get(key)
                if saved and saved[0] > time.monotonic():
                    cache.move_to_end(key)
                    return replace(saved[1], requester=requester)
            try:
                result = await asyncio.wait_for(previous(self, query, requester), timeout=budget)
            except asyncio.TimeoutError as exc:
                LOG.warning('MG29 METADATA | deadline_s=%d | source=%s', budget,
                            'link' if key is None else 'name')
                raise MusicError('A pesquisa demorou demais. Tente um link direto ou novamente mais tarde.') from exc
            if key and cache_ttl:
                cache[key] = (time.monotonic() + cache_ttl, result)
                cache.move_to_end(key)
                while len(cache) > 96:
                    cache.popitem(last=False)
            LOG.info('MG29 METADATA | status=ok elapsed_ms=%d source=%s',
                     int((time.monotonic()-started)*1000), 'link' if key is None else 'name')
            return result
        except asyncio.CancelledError:
            raise
        finally:
            semaphore.release()

    stable_lookup._mg62729 = True

    async def threaded_artwork(self, track, folder):
        t0 = time.monotonic()
        raw = None
        if track.thumbnail:
            try:
                raw, _, _ = await asyncio.wait_for(
                    self.web.bytes(track.thumbnail, limit=4_000_000),
                    timeout=_setting('MG_MUSIC_COVER_FETCH_TIMEOUT', 5, 2, 12))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.debug('MG29 ARTWORK | remote_cover_unavailable=%s', type(exc).__name__)
        result = await asyncio.to_thread(_render_artwork, raw, Path(folder))
        LOG.info('MG29 ARTWORK | done elapsed_ms=%d', int((time.monotonic()-t0)*1000))
        return result

    threaded_artwork._mg62729 = True
    MusicMedia.lookup = stable_lookup
    MusicMedia.artwork = threaded_artwork
    _INSTALLED = True
    LOG.info('MG29 INSTALLED | metadata_budget=%ds concurrency=%d artwork=threaded cache_ttl=%ds',
             budget, _setting('MG_MUSIC_LOOKUP_CONCURRENCY', 1, 1, 2), cache_ttl)
    return True
