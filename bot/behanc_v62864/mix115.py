"""Bounded recovery for the existing /play YouTube mix feeder.

No /mix command, no new music engine, no extra poller. Requires Mix107.
"""
from __future__ import annotations
import asyncio
from collections import defaultdict
from contextlib import suppress
import logging
import time

LOG = logging.getLogger('behanc.mix115')


def _busy(error):
    msg = str(error).casefold()
    return any(x in msg for x in ('queue is full', 'fila cheia', 'three tracks waiting',
        'too many tracks', 'queue busy', 'fila ocupada', 'rate limit', 'retryafter'))


async def _feed(self):
    """For a permanently invalid entry, advance instead of retrying forever."""
    music = self.ctl.obj.s.music
    was_active = bool(music.current)
    initial = True
    idle_since = None
    failures = defaultdict(int)
    recovered = set()
    try:
        while not self.closed:
            if not self.pending:
                if self.done:
                    break
                self.event.clear()
                try:
                    await asyncio.wait_for(self.event.wait(), 3)
                except asyncio.TimeoutError:
                    pass
                continue
            if len(music.queue) >= 1 or music.state in ('loading', 'paused') or music._request_skip:
                await asyncio.sleep(.65)
                continue
            if not music.current and self.enqueued:
                if idle_since is None:
                    idle_since = time.monotonic()
                if was_active and time.monotonic() - idle_since > 12:
                    LOG.info('MIX115 stopped: voice queue inactive')
                    break
            else:
                idle_since = None
            if music.current and music.state == 'playing':
                was_active = True
            track = self.pending[0]
            key = track.url
            ready = await self._ready_track(track)
            if ready is None:
                self.pending.popleft()
                self.skipped += 1
                LOG.info('MIX115 skipped: metadata unavailable, item=%s', self.discovered-self.skipped)
                continue
            try:
                await self.ctl.obj.music.enqueue(ready, self.chat)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures[key] += 1
                if _busy(exc) and failures[key] < 12:
                    await asyncio.sleep(2)
                    continue
                # A flat playlist entry may look valid but disagree with the
                # music selection validator. Fetch a fresh authoritative record
                # for only this entry, once; never bypass selected-track checks.
                if key not in recovered and not _busy(exc):
                    recovered.add(key)
                    try:
                        fresh = await asyncio.wait_for(
                            music.media.lookup(track.url, self.requester), timeout=24)
                        if fresh is not None and fresh.url == track.url and 1 <= fresh.duration <= music.media.max_duration:
                            self.pending[0] = fresh
                            LOG.info('MIX115 metadata refreshed for rejected item')
                            await asyncio.sleep(.25)
                            continue
                    except asyncio.CancelledError:
                        raise
                    except Exception as lookup_exc:
                        LOG.info('MIX115 metadata refresh failed: %s', type(lookup_exc).__name__)
                LOG.warning('MIX115 entry skipped after enqueue refusal: kind=%s attempts=%s',
                            type(exc).__name__, failures[key])
                self.pending.popleft()
                self.skipped += 1
                continue
            self.pending.popleft()
            failures.pop(key,None)
            self.enqueued += 1
            if initial:
                initial = False
                await self.notify('Mix ativo · próximas faixas preparadas automaticamente.')
            prefetch = getattr(self.ctl.obj.music, 'prefetch', None)
            if prefetch is not None and callable(getattr(prefetch, 'schedule', None)):
                with suppress(Exception):
                    prefetch.schedule()
            await asyncio.sleep(.45)
        if initial and not self.closed:
            await self.notify('Mix indisponível. Nenhuma faixa válida foi encontrada.')
        LOG.info('MIX115 completed: found=%d enqueued=%d skipped=%d',
                 self.discovered, self.enqueued, self.skipped)
    except asyncio.CancelledError:
        raise
    finally:
        if self.ctl.sessions.get(self.chat) is self:
            self.ctl.sessions.pop(self.chat, None)
        if self.loader and not self.loader.done():
            self.loader.cancel()
            await asyncio.gather(self.loader, return_exceptions=True)


def install(obj):
    """Patch only the known Mix107 feeder; leave /play command registration alone."""
    from . import mix107
    if getattr(obj, '_mix115', False):
        return
    if not getattr(obj, '_mix107', None):
        raise RuntimeError('Mix115 requires the existing /play Mix107 integration')
    old = mix107.MixSession.feed
    if old.__module__ != mix107.__name__ or old.__name__ != 'feed':
        raise RuntimeError('Mix115 refused unknown third-party mix feeder')
    mix107.MixSession.feed = _feed
    # MG143: extend the existing feeder; do not register a second /play handler.
    from .mix143 import install as install_mix143
    install_mix143(obj)
    obj._mix115 = True
    LOG.info('MIX115 enabled: bounded invalid-track recovery (no new command)')
