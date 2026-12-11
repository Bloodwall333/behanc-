"""Screen-only low-latency, resumable public HTTPS MP4 spool (MediaGuard 6.25.8).

Each transfer is bound to a single validated public URL and a private loopback
capability. Does not expose FFmpeg to untrusted remote manifests, bypass DRM,
share credentials or alter music/download/call codecs. The existing extractor
remains the fallback when the source is not a fast-start audio/video MP4.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from .network_safety import child_environment, public_client, public_https_url
from .progressive import ProgressiveMedia, ProgressiveSession, ProgressiveUnavailable, has_faststart_mp4
from .call_media import probe_media

LOG = logging.getLogger('media_guard.screen_fast')


def bounded_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


def is_direct_mp4(url: str) -> bool:
    try:
        return public_https_url(url) and urlsplit(url).path.lower().endswith(('.mp4', '.m4v', '.mov'))
    except (TypeError, ValueError):
        return False


def _range_start(value: str):
    match = re.fullmatch(r'bytes\s+(\d+)-(\d+)/(\d+|\*)', value.strip(), re.I)
    if not match:
        return None
    start, end = int(match.group(1)), int(match.group(2))
    total = int(match.group(3)) if match.group(3) != '*' else None
    return (start, end, total) if end >= start and (total is None or end < total) else None


def _layout(path: Path) -> str:
    """Return 'tail' as soon as mdat occurs before moov, avoiding long waits."""
    if not path.is_file():
        return 'waiting'
    size = path.stat().st_size
    if size < 16:
        return 'waiting'
    with path.open('rb') as file:
        pos, scanned, ftyp = 0, 0, False
        while pos + 8 <= size and scanned < 128:
            file.seek(pos)
            box = file.read(16)
            length = int.from_bytes(box[:4], 'big')
            name = box[4:8]
            head = 8
            if length == 1:
                if len(box) < 16:
                    return 'waiting'
                length, head = int.from_bytes(box[8:16], 'big'), 16
            if length < head or (pos == 0 and name != b'ftyp'):
                return 'unsupported'
            if name == b'ftyp':
                ftyp = True
            if name == b'mdat' and ftyp:
                return 'tail'
            if pos + length > size:
                return 'waiting'
            if name == b'moov' and ftyp:
                return 'ready'
            pos += length
            scanned += 1
    return 'waiting'


# MG_SCREEN_STABILITY_V6259
def _initial_buffer_target(*, minimum: int, maximum: int, bytes_per_second: float | None,
                           transfer_per_second: float | None) -> int:
    """Bounded bitrate-aware startup reservoir; never changes media quality.

    More buffered seconds are needed if transport barely covers video rate.
    When bitrate or speed is unknown, prefer a moderate byte floor.
    """
    if not bytes_per_second or bytes_per_second <= 0:
        return min(maximum, max(minimum, 16 * 1024 * 1024))
    # A fast connection can refill the buffer during playback. A slower
    # connection needs more runway instead of delivering frozen frames.
    seconds = (18 if transfer_per_second and
               transfer_per_second >= bytes_per_second * 1.65 else
               32 if transfer_per_second and
               transfer_per_second >= bytes_per_second * 1.22 else 55)
    return min(maximum, max(minimum, int(bytes_per_second * seconds)))


class ScreenSpoolSession(ProgressiveSession):
    """Resumable single MP4 download compatible with original local loopback."""
    announced_total = 0  # MG_SCREEN_SPOOL_ANNOUNCED_62715

    async def _download(self):
        url = self.offer.get('url')
        if not public_https_url(url):
            self.error = ProgressiveUnavailable('Only public HTTPS MP4 sources are supported.')
            self.finished = True
            async with self._cond:
                self._cond.notify_all()
            return
        raw_headers = self.offer.get('headers') or {}
        headers = {k: v for k, v in raw_headers.items()
                   if isinstance(k, str) and isinstance(v, str)
                   and k.lower() in ('user-agent', 'referer') and len(v) < 1024}
        attempts = bounded_int('SCREEN_STREAM_RETRIES', 4, 1, 8)
        # yt-dlp may return an approximate size; trust only HTTP byte counts.
        total = None
        validator = None
        start_time = time.monotonic()
        completed = False
        self.announced_total = total
        self.download_bps = None
        self._download_started = start_time
        last_exc = None
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            for attempt in range(attempts):
                if self._closed:
                    break
                try:
                    offset = self.size
                    req_headers = {**headers, **({'Range': f'bytes={offset}-',
                                                **({'If-Range': validator} if validator else {})}
                                               if offset else {})}
                    async with public_client(timeout=httpx.Timeout(55, connect=10, read=40),
                                             headers=req_headers) as client:
                        async with client.stream('GET', url) as response:
                            status = response.status_code
                            if status in (429, 500, 502, 503, 504):
                                retry_header = response.headers.get('retry-after', '').strip()
                                if status == 429 and retry_header.isdecimal():
                                    pause = int(retry_header)
                                    if pause > 30:
                                        raise ProgressiveUnavailable('Media host rate-limited this link; retry later.')
                                    if pause:
                                        await asyncio.sleep(pause)
                                raise httpx.ReadError(f'Temporary media host status {status}.')
                            if response.is_redirect or status not in (200, 206):
                                raise ProgressiveUnavailable(f'Public media server returned HTTP {status}.')
                            mime = response.headers.get('content-type', '').split(';')[0].lower()
                            if mime not in ('video/mp4', 'application/mp4', 'application/octet-stream',
                                            'binary/octet-stream', 'video/quicktime', ''):
                                raise ProgressiveUnavailable('Source is not a downloadable MP4 file.')
                            if offset:
                                cr = _range_start(response.headers.get('content-range', ''))
                                if response.status_code != 206 or cr is None or cr[0] != offset:
                                    raise ProgressiveUnavailable('Host does not support safe byte-range resumption.')
                                if cr[2]:
                                    if total is not None and total != cr[2]:
                                        raise ProgressiveUnavailable('Media size changed during recovery.')
                                    total = cr[2]
                            else:
                                if response.status_code != 200:
                                    raise ProgressiveUnavailable('Initial response was not a complete MP4.')
                                length = response.headers.get('content-length', '')
                                if length.isdecimal():
                                    announced = int(length)
                                    if total is not None and total != announced:
                                        raise ProgressiveUnavailable('Media size disagrees with metadata.')
                                    total = announced
                            if not offset:
                                validator = response.headers.get('etag') or response.headers.get('last-modified')
                                if validator and ('\r' in validator or '\n' in validator or len(validator) > 256):
                                    validator = None
                            self.announced_total = total
                            if total and total > self.max_bytes:
                                raise ProgressiveUnavailable('Movie exceeds configured screen file size limit.')
                            mode = 'ab' if offset else 'wb'
                            with self.file.open(mode) as output:
                                async for chunk in response.aiter_bytes(1024 * 1024):
                                    if not chunk:
                                        continue
                                    if self.size + len(chunk) > self.max_bytes:
                                        raise ProgressiveUnavailable('Movie exceeds configured screen file size limit.')
                                    if (self.size % (16 * 1024 * 1024) < len(chunk)
                                            and shutil.disk_usage(self.file.parent).free < 256 * 1024 * 1024):
                                        raise ProgressiveUnavailable('Progressive buffer disk reserve reached; use /screen file.')
                                    output.write(chunk)
                                    output.flush()  # Make newly appended bytes visible to localhost readers.
                                    async with self._cond:
                                        self.size += len(chunk)
                                        self.last_progress = time.monotonic()
                                        self._cond.notify_all()
                                    elapsed = max(.1, time.monotonic() - start_time)
                                    self.download_bps = self.size / elapsed
                                    if self.notify and (self.size // (4 * 1024 * 1024) !=
                                                        (self.size - len(chunk)) // (4 * 1024 * 1024)):
                                        await self.notify({'stage': 'downloading', 'downloaded': self.size,
                                                           'total': total, 'speed': self.size / elapsed,
                                                           'eta': (max(0, total - self.size) * elapsed / self.size
                                                                   if total and self.size else None)})
                            if total is not None and self.size != total:
                                raise httpx.ReadError('Incomplete public MP4 download.')
                            if self.size == 0:
                                raise ProgressiveUnavailable('Empty public MP4 response.')
                            completed = True
                            break
                except asyncio.CancelledError:
                    raise
                except ProgressiveUnavailable as exc:
                    last_exc = exc
                    break  # Access, format, size and Range failures are not transient.
                except (httpx.HTTPError, asyncio.TimeoutError, OSError) as exc:
                    last_exc = exc
                    if attempt == attempts - 1:
                        break
                    delay = min(12.0, 1.2 * (2 ** attempt))
                    if self.notify:
                        await self.notify({'stage': 'retry', 'downloaded': self.size,
                                           'total': total, 'attempt': attempt + 2})
                    await asyncio.sleep(delay)
            if not completed and not self._closed:
                name = type(last_exc).__name__ if last_exc else 'interrupted'
                self.error = ProgressiveUnavailable(f'Public stream download stopped ({name}).')
                LOG.warning('SCREEN progressive transfer ended: %s, received=%s', name, self.size)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = ProgressiveUnavailable(f'Screen transfer stopped ({type(exc).__name__}).')
            LOG.warning('SCREEN progressive unexpected transfer error: %s', type(exc).__name__)
        finally:
            async with self._cond:
                self.finished = True
                self._cond.notify_all()

    def estimated_video_bps(self):
        """Estimate compressed bitrate from verified HTTP size or MP4 metadata."""
        try:
            duration = float(self.offer.get('duration') or 0)
        except (TypeError, ValueError):
            duration = 0.0
        total = self.announced_total
        if duration > 0 and total and total > 0:
            return total / duration
        try:
            bitrate = int((getattr(self, '_startup_probe', None) or {})
                          .get('format', {}).get('bit_rate') or 0)
            if 0 < bitrate < 150_000_000:
                return bitrate / 8
        except (TypeError, ValueError, AttributeError):
            pass
        return None

    def buffer_seconds(self, playback_position=0.0):
        bitrate = self.estimated_video_bps()
        if bitrate is None:
            return None
        return max(0.0, self.size / bitrate - max(0.0, float(playback_position)))

    async def fast_ready(self):
        # MG_SCREEN_STABILITY_V6259: ensure real video runway, not just a
        # fixed 6 MB. On good networks this fills quickly; slow networks must
        # buffer longer rather than start a stream that will repeatedly starve.
        startup = bounded_int('SCREEN_STREAM_STARTUP_SECONDS', 85, 20, 180)
        minimum = bounded_int('SCREEN_STREAM_INITIAL_MB', 12, 4, 48) * 1024 * 1024
        maximum = bounded_int('SCREEN_STREAM_BUFFER_CAP_MB', 96, 24, 256) * 1024 * 1024
        maximum = max(minimum, maximum)
        deadline = time.monotonic() + startup
        self._startup_probe = None
        next_probe_at = minimum
        probe_attempts = 0
        while True:
            if self.error:
                raise ProgressiveUnavailable(str(self.error))
            state = _layout(self.file)
            if state == 'tail':
                raise ProgressiveUnavailable('MP4 metadata is stored at the end; full download required.')
            if state == 'unsupported':
                raise ProgressiveUnavailable('Source is not a supported fast-start MP4.')
            if state == 'ready' and self.size >= next_probe_at and probe_attempts < 2:
                # Source duration is usually unknown for a direct MP4 URL;
                # extract it from the already buffered header for bitrate math.
                probe_attempts += 1
                next_probe_at = self.size + 8 * 1024 * 1024
                try:
                    self._startup_probe = await asyncio.wait_for(probe_media(self.file), 7)
                    duration = float(self._startup_probe.get('format', {}).get('duration') or 0)
                    if 0 < duration <= 86400:
                        self.offer['duration'] = duration
                except (ValueError, OSError, asyncio.TimeoutError, TypeError):
                    pass
            target = _initial_buffer_target(
                minimum=minimum, maximum=maximum,
                bytes_per_second=self.estimated_video_bps(),
                transfer_per_second=self.download_bps)
            if state == 'ready' and (self.size >= target or self.finished):
                if has_faststart_mp4(self.file):
                    LOG.info('SCREEN buffered startup %.1f MiB, estimated_avail=%.1fs, transfer=%.2f MiB/s',
                             self.size / 1048576, self.buffer_seconds() or 0,
                             (self.download_bps or 0) / 1048576)
                    return
            if self.finished:
                raise ProgressiveUnavailable('Progressive MP4 buffer is incomplete or unsupported.')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProgressiveUnavailable('Progressive startup could not obtain a safe reservoir.')
            async with self._cond:
                try:
                    await asyncio.wait_for(self._cond.wait(), min(1.0, remaining))
                except asyncio.TimeoutError:
                    pass


async def try_mp4(extractor, url, folder, notify, *, referer=None, offer=None):
    """Return a verified progressive item or None; never expose partial files."""
    if not public_https_url(url):
        return None
    offer = dict(offer or {})
    offer.setdefault('url', url)
    offer.setdefault('title', Path(urlsplit(url).path).name[:110] or 'public video')
    offer.setdefault('duration', 0)
    offer.setdefault('height', '?')
    headers = dict(offer.get('headers') or {})
    if referer and public_https_url(referer):
        parsed = urlsplit(referer)
        headers.setdefault('Referer', f'{parsed.scheme}://{parsed.netloc}/')
    offer['headers'] = headers
    if not public_https_url(offer['url']):
        return None
    session = None
    try:
        await extractor.s.web.validate(offer['url'])
        session = ScreenSpoolSession(extractor.s.config.data_dir, folder, offer,
                                     max_bytes=extractor.max_bytes, notify=notify)
        await session.start()
        await notify({'stage': 'buffering', 'title': offer['title'], 'quality': offer['height']})
        await session.fast_ready()
        probe = getattr(session, '_startup_probe', None) or await probe_media(session.file)
        kinds = {s.get('codec_type') for s in probe.get('streams', ())}
        if not {'audio', 'video'}.issubset(kinds):
            raise ProgressiveUnavailable('Progressive MP4 requires audio and video tracks.')
        duration = float(probe.get('format', {}).get('duration') or 0)
        if duration and duration > extractor.max_seconds:
            raise ProgressiveUnavailable('Video exceeds configured screen duration.')
        if not offer.get('duration') and duration > 0:
            session.offer['duration'] = duration
        media = ProgressiveMedia(session)
        media.size = session.announced_total or session.size
        return media
    except asyncio.CancelledError:
        if session:
            await session.close()
        raise
    except (ProgressiveUnavailable, httpx.HTTPError, OSError, ValueError, asyncio.TimeoutError) as exc:
        LOG.info('Screen progressive route unavailable (%s); using normal extraction', type(exc).__name__)
        if session:
            await session.close()
        return None


async def probe_public_offer(url, *, max_bytes, max_seconds, fast=False):
    """Bounded no-cookie yt-dlp discovery for a specific public episode/page."""
    if not public_https_url(url):
        return None
    timeout = bounded_int('SCREEN_PAGE_PROBE_TIMEOUT', 7, 3, 16)
    command = [sys.executable, '-m', 'bot.progressive_probe', '--url', url,
               '--max-bytes', str(max_bytes), '--max-seconds', str(max_seconds),
               '--min-height', '360' if fast else '720', '--public-extractor']
    proc = await asyncio.create_subprocess_exec(*command,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=child_environment(), cwd=str(Path(__file__).resolve().parent.parent),
        start_new_session=True)
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), timeout)
        if proc.returncode or len(output) > 16000:
            return None
        import json
        offer = json.loads(output)
        return offer if isinstance(offer, dict) and public_https_url(offer.get('url')) else None
    except (asyncio.TimeoutError, ValueError, UnicodeError):
        return None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
