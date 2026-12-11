"""BEHANC v6.28.61: bounded queued-track audio preparation.

No new MTProto session, no FFmpeg/NTgCalls changes, no network bypass.
Download is performed only while another track is ALREADY playing, and
one extra item at most; reused at transition without re-downloading.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
import shutil
import tempfile
import time

LOG = logging.getLogger('media_guard.music.faststart61')
_INSTALLED = False


def _bounded(name, default, minimum, maximum):
    try:
        return min(max(int(os.getenv(name, str(default))), minimum), maximum)
    except (TypeError, ValueError):
        return default


def _key(track):
    from .music_media import safe_meta_url
    return hashlib.sha256(safe_meta_url(track.url).encode('utf-8')).hexdigest()


def _good(path, maximum):
    p = Path(path)
    if p.is_symlink() or not p.is_file():
        return False
    try:
        return 0 < p.stat().st_size <= maximum and p.suffix.lower() in (
            '.m4a', '.mp4', '.webm', '.opus', '.ogg', '.mp3', '.aac', '.flac', '.wav')
    except OSError:
        return False


class Prefetch:
    def __init__(self, music):
        self.music = music
        self.task = None
        self.key = None
        self.item = None  # (hash, native path, folder, monotonic)
        self.root = Path(music.s.config.data_dir) / '.mg61_prefetch'
        self.enabled = _bounded('MG61_PLAY_PREFETCH', 1, 0, 1) == 1
        self.min_free = _bounded('MG61_MIN_FREE_MB', 256, 128, 2048) * 1024 * 1024
        self.max_wait = _bounded('MG61_PREFETCH_WAIT', 2, 0, 5)
        self.max_bytes = min(music.media.max_bytes, 48 * 1024 * 1024)
        self.original_download = music.media.download_voice
        self._lock = asyncio.Lock()

    def _free_ok(self):
        self.root.parent.mkdir(parents=True, exist_ok=True)
        if self.root.is_symlink():
            return False
        return shutil.disk_usage(self.root.parent).free >= self.min_free

    async def _dispose(self, item):
        if item:
            folder = Path(item[2])
            if folder.is_dir() and not folder.is_symlink() and folder.parent == self.root:
                await asyncio.to_thread(shutil.rmtree, folder, True)

    async def _cancel(self):
        old = self.task
        self.task = None
        self.key = None
        if old and not old.done():
            old.cancel()
            await asyncio.gather(old, return_exceptions=True)

    async def _clear(self):
        await self._cancel()
        item, self.item = self.item, None
        await self._dispose(item)

    async def close(self):
        await self._clear()

    def schedule(self):
        if not self.enabled or self.music.state != 'playing' or not self.music.current:
            return
        if not self.music.s.voice.connected or self.music._request_skip:
            return
        if not self.music.queue or self.music._audio_resume_pending:
            return
        next_track = self.music.queue[0]
        try:
            key = _key(next_track)
        except (ValueError, TypeError):
            return
        if self.item and self.item[0] == key and _good(self.item[1], self.max_bytes):
            return
        if self.task and not self.task.done() and self.key == key:
            return
        # No unbounded task fanout. Old work must terminate before new work starts.
        if self.task and not self.task.done():
            return
        if self.item and self.item[0] != key:
            asyncio.create_task(self._dispose(self.item), name='mg61_purge_stale_audio')
            self.item = None
        try:
            if not self._free_ok():
                LOG.info('MG61 prefetch | skipped=low_disk')
                return
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            return
        self.key = key
        self.task = asyncio.create_task(self._produce(next_track, key), name='mg61_next_audio')

    async def _produce(self, track, key):
        folder = None
        started = time.monotonic()
        try:
            folder = Path(tempfile.mkdtemp(prefix='mg61_', dir=self.root))
            # Delegate all HTTPS, source limits and ffprobe checks to installed downloader.
            path = await self.original_download(track, folder)
            if not _good(path, self.max_bytes):
                raise ValueError('invalid_audio_file')
            async with self._lock:
                if self.key != key or self.music._request_skip or not any(
                    _key(t) == key for t in list(self.music.queue)[:1]):
                    return
                self.item = (key, str(path), str(folder), time.monotonic())
                folder = None
            LOG.info('MG61 prefetch | ready=1 seconds=%.2f', time.monotonic()-started)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.info('MG61 prefetch | unavailable=%s seconds=%.2f', type(exc).__name__, time.monotonic()-started)
        finally:
            if folder:
                await asyncio.to_thread(shutil.rmtree, folder, True)

    async def download(self, track, folder):
        started = time.monotonic()
        key = _key(track)
        cached = False
        try:
            # The prefetched item may still be completing, but never let that
            # wait indefinitely delay the actively requested track.
            if self.task and self.key == key and not self.task.done() and self.max_wait:
                try:
                    await asyncio.wait_for(asyncio.shield(self.task), self.max_wait)
                except (asyncio.TimeoutError, Exception):
                    pass
            async with self._lock:
                item = self.item
                if item and item[0] == key and time.monotonic()-item[3] <= 600:
                    if _good(item[1], self.max_bytes):
                        dest = Path(folder) / ('voice' + Path(item[1]).suffix)
                        Path(folder).mkdir(parents=True, exist_ok=True)
                        try:
                            await asyncio.to_thread(shutil.copyfile, item[1], dest)
                            if _good(dest, self.max_bytes):
                                cached = True
                                LOG.info('MG61 download | cache=prefetch seconds=%.2f', time.monotonic()-started)
                                return dest
                        except OSError:
                            pass
                        dest.unlink(missing_ok=True)
            result = await self.original_download(track, folder)
            LOG.info('MG61 download | cache=%s seconds=%.2f', 'miss' if not cached else 'hit', time.monotonic()-started)
            return result
        finally:
            if self.key == key and self.task and self.task.done():
                self.key = None
                self.task = None
            # Reclaim only AFTER current file has been independently copied.
            if cached:
                stale, self.item = self.item, None
                if stale:
                    await self._dispose(stale)


def install(Music):
    global _INSTALLED
    if _INSTALLED or getattr(Music.__init__, '_mg61_wrapped', False):
        return False
    old_init = Music.__init__
    old_enqueue = Music.enqueue
    old_prepare = Music._prepare_current
    old_stop = Music.stop

    def __init__(self, *args, **kwargs):
        old_init(self, *args, **kwargs)
        self._mg61 = Prefetch(self)
        # Wrap only this music instance; preserve existing MG28 and MG33 wrappers.
        self.media.download_voice = self._mg61.download

    async def enqueue(self, query, requester, chat_id):
        t = time.monotonic()
        try:
            return await old_enqueue(self, query, requester, chat_id)
        finally:
            LOG.info('MG61 timing | stage=lookup_enqueue seconds=%.2f', time.monotonic()-t)
            if hasattr(self, '_mg61'):
                self._mg61.schedule()

    async def _prepare_current(self, track):
        t = time.monotonic()
        try:
            return await old_prepare(self, track)
        finally:
            LOG.info('MG61 timing | stage=voice_start total=%.2f state=%s',
                     time.monotonic()-t, self.state)
            if hasattr(self, '_mg61'):
                self._mg61.schedule()

    async def stop(self):
        try:
            return await old_stop(self)
        finally:
            if hasattr(self, '_mg61'):
                await self._mg61.close()

    __init__._mg61_wrapped = True
    Music.__init__ = __init__
    Music.enqueue = enqueue
    Music._prepare_current = _prepare_current
    Music.stop = stop
    _INSTALLED = True
    LOG.info('MG61 MUSIC | faststart installed | voice unchanged | queue_prefetch=1')
    return True
