"""Coalesced metadata lookup with a bounded per-instance success-only cache.

No shared cross-chat profile information, external proxies, or changes to provider
security rules. Telegram response still depends on network/provider availability.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import replace
import time


def install(cls):
    """MG74: no orphaned shielded metadata tasks after timeout or cancellation."""
    import logging
    import os
    from .music_media import MusicError, source_query
    if getattr(cls, '_mg_fast_v617', False):
        return
    original = cls.lookup
    log = logging.getLogger('media_guard.music_fast_v617')

    def _budget():
        try:
            return max(8.0, min(40.0, float(os.getenv('MG74_MUSIC_METADATA_DEADLINE', '26'))))
        except (TypeError, ValueError):
            return 26.0

    async def lookup(self, query, requester=0):
        key = source_query(query)
        started = time.monotonic()
        if not hasattr(self, '_mg_lookup_cache_v617'):
            self._mg_lookup_cache_v617 = OrderedDict()
            self._mg_lookup_jobs_v617 = {}
            self._mg_lookup_waiters_v617 = {}
            self._mg_lookup_guard_v617 = asyncio.Lock()
        cache = self._mg_lookup_cache_v617
        saved = cache.get(key)
        if saved and saved[0] > started and (
            not hasattr(self, 'max_duration') or
            1 <= getattr(saved[1], 'duration', 0) <= self.max_duration
        ):
            cache.move_to_end(key)
            return replace(saved[1], requester=requester)
        if saved:
            cache.pop(key, None)

        mode = 'url' if key.startswith('https://') else 'name'
        async with self._mg_lookup_guard_v617:
            jobs = self._mg_lookup_jobs_v617
            waiters = self._mg_lookup_waiters_v617
            task = jobs.get(key)
            if task is None or task.done():
                # No unbounded queues of slow YouTube subprocesses.
                if len([t for t in jobs.values() if not t.done()]) >= 12:
                    raise MusicError('Music search queue is busy. Please retry shortly.')

                async def resolve():
                    result = await original(self, query, 0)
                    cache[key] = (time.monotonic() + 120.0, result)
                    cache.move_to_end(key)
                    while len(cache) > 48:
                        cache.popitem(last=False)
                    return result

                task = asyncio.create_task(resolve(), name='music_metadata_v617')
                jobs[key] = task
                waiters[task] = 0

                def on_complete(done, lookup_key=key):
                    # Consume even unobserved exceptions without printing media URLs.
                    try:
                        done.exception()
                    except asyncio.CancelledError:
                        pass
                    if jobs.get(lookup_key) is done:
                        jobs.pop(lookup_key, None)
                    waiters.pop(done, None)
                task.add_done_callback(on_complete)
            waiters[task] = waiters.get(task, 0) + 1

        try:
            # Shield only while another caller may be waiting for the same task.
            # The last waiter explicitly cancels it in finally below.
            result = await asyncio.wait_for(asyncio.shield(task), _budget())
            log.info('MG74 METADATA | success=1 source=%s elapsed_ms=%d',
                     mode, int((time.monotonic()-started)*1000))
            return replace(result, requester=requester)
        except asyncio.TimeoutError as exc:
            log.warning('MG74 METADATA | timeout=1 source=%s elapsed_ms=%d',
                        mode, int((time.monotonic()-started)*1000))
            raise MusicError('Music metadata search timed out. Try a direct public link or retry later.') from exc
        except asyncio.CancelledError:
            log.info('MG74 METADATA | caller_cancelled=1 source=%s', mode)
            raise
        except Exception as exc:
            log.warning('MG74 METADATA | provider_error=%s source=%s elapsed_ms=%d',
                        type(exc).__name__, mode, int((time.monotonic()-started)*1000))
            raise
        finally:
            async with self._mg_lookup_guard_v617:
                count = self._mg_lookup_waiters_v617.get(task, 0) - 1
                if count <= 0:
                    self._mg_lookup_waiters_v617.pop(task, None)
                    if not task.done():
                        # Cancellation propagates to the yt-dlp command wrapper,
                        # which kills its FFmpeg/yt-dlp process group.
                        task.cancel()
                        log.warning('MG74 METADATA | orphan_cancelled=1 source=%s', mode)
                else:
                    self._mg_lookup_waiters_v617[task] = count

    cls.lookup = lookup
    cls._mg_fast_v617 = True
    cls._mg74_singleflight = True
