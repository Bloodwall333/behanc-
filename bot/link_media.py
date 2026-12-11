"""Bounded public media downloads with visible Telegram progress.

No private network URLs, no paid API and no DRM/cookie extraction. yt-dlp is
executed in a killable child process to avoid blocking the Telegram event loop.
"""
from __future__ import annotations
from .screen_protocol_v6274 import iter_screen_sources  # MG6274_LINKS

import asyncio
import json
import logging
import os
import re
import signal
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .web import public_url
from .link_gallery import extract_gallery, extract_video_links, _video_extension
from .screen_album_v62712 import collect_video_candidates, retrieve_screen_video, screen_movie_download_timeout  # MG62713_ALBUM_COMPAT
from .network_safety import public_client, child_environment
from .workload import media_slot

LOG = logging.getLogger('media_guard.link_media')


class LinkMediaError(ValueError):
    pass


def media_failure(exc):
    """Brief, actionable diagnostics without leaking signed URLs or share keys."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return f'HTTP {code} from the media host' + (
            ' (access denied, expired link or hotlink restriction)' if code in (401, 403) else
            ' (rate limited)' if code == 429 else
            ' (file unavailable)' if code in (404, 410) else
            ' (remote server error)' if code >= 500 else '')
    if isinstance(exc, httpx.TimeoutException):
        return 'Connection or download timeout'
    if isinstance(exc, httpx.RequestError):
        return f'Network error ({type(exc).__name__})'
    reason = re.sub(r'https?://[^\s<>\"\']+', '[public URL]', str(exc)[:600])
    return (reason or type(exc).__name__)[:240]


def public_referer(page):
    """Send only the page origin as an ordinary Referer, never query/share keys."""
    if not page or not public_url(page):
        return None
    parsed = urlsplit(page)
    return f'https://{parsed.hostname}/'


def safe_link(value: str) -> str:
    value = (value or '').strip()
    if not 12 <= len(value) <= 2048 or any(x in value for x in ('\x00', '\r', '\n')):
        raise LinkMediaError('Use /download or /screen followed by one public HTTPS link.')
    if not public_url(value):
        raise LinkMediaError('Only public HTTPS links without credentials or custom ports are supported.')
    host = (urlsplit(value).hostname or '').lower()
    if host in {'localhost', 'localhost.localdomain'} or host.endswith(('.localhost', '.test', '.invalid', '.example')):
        raise LinkMediaError('Local and reserved hostnames are not supported.')
    return value



def _image_extension(url):
    return urlsplit(url).path.lower().endswith(('.jpg', '.jpeg', '.png', '.webp', '.gif'))

def human_size(size):
    if size is None:
        return 'unknown'
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return f'{size:.1f} {unit}'
        size /= 1024


def time_label(seconds):
    if seconds is None or not isinstance(seconds, (int, float)) or seconds < 0:
        return 'unknown'
    seconds = int(seconds)
    if seconds >= 3600:
        return f'{seconds // 3600}h {(seconds % 3600) // 60}m'
    if seconds >= 60:
        return f'{seconds // 60}m {seconds % 60}s'
    return f'{seconds}s'


@dataclass
class MediaResult:
    file: Path
    kind: str
    title: str
    source: str
    size: int
    duration: int | None = None


@dataclass
class MediaBatch:
    items: list[MediaResult]
    source: str
    truncated: bool = False

    @property
    def size(self):
        return sum(item.size for item in self.items)


class LinkMedia:
    def __init__(self, service, *, max_mb=None, max_minutes=None, mode='download'):
        self.s = service
        self.screen = mode == 'screen'
        self._screen_stream_v6258 = self.screen
        if mode not in ('download', 'screen'):
            raise ValueError('Unrecognized media mode.')
        if self.screen:
            mb = self._setting('SCREEN_MAX_MB', 3584, 20, 4096)
            minutes = self._setting('SCREEN_MAX_MINUTES', 240, 1, 240)
        else:
            mb = self._setting('LINK_MAX_MB', 45, 5, 48)
            minutes = self._setting('LINK_MAX_MINUTES', 30, 1, 120)
        self.max_bytes = mb * 1024 * 1024 if max_mb is None else int(max_mb * 1024 * 1024)
        self.max_seconds = minutes * 60 if max_minutes is None else int(max_minutes * 60)
        self.max_items = (self._setting('SCREEN_MAX_ITEMS', 40, 1, 60) if self.screen
                          else self._setting('LINK_MAX_ITEMS', 20, 1, 50))
        self.max_total_bytes = max(self.max_bytes, self._setting(
            'SCREEN_PLAYLIST_MAX_TOTAL_MB', 4096, 100, 8192) * 1024 * 1024) if self.screen else max(
            self.max_bytes, self._setting('LINK_MAX_TOTAL_MB', 150, 20, 400) * 1024 * 1024)
        self._slots = asyncio.Semaphore(2)
        self._running = set()

    @staticmethod
    def _setting(key, default, minimum, maximum):
        value = int(os.environ.get(key, str(default)))
        if not minimum <= value <= maximum:
            raise ValueError(f'{key} must be between {minimum} and {maximum}.')
        return value

    async def resolve(self, value, *, referer=None):
        """Resolve HTTP redirects only after checking every public HTTPS hop."""
        url = safe_link(value)
        # The video extractor understands short YouTube URLs directly. Avoid
        # redundant HEAD requests that are often rejected or slow.
        if (urlsplit(url).hostname or '').lower() in (
                'youtu.be', 'www.youtu.be', 'youtube.com', 'www.youtube.com',
                'm.youtube.com', 'music.youtube.com'):
            await self.s.web.validate(url)
            return url, {'type': 'text/html'}, 200
        async with public_client(timeout=httpx.Timeout(12, connect=8),
                                     headers={'User-Agent': 'Mozilla/5.0 (compatible; MediaGuard/4.6)',
                                              **({'Referer': public_referer(referer)} if public_referer(referer) else {})}) as client:
            for _ in range(6):
                await self.s.web.validate(url)
                try:
                    response = await client.request('HEAD', url)
                    if response.status_code in (403, 405, 406, 501):
                        async with client.stream('GET', url, headers={'Range': 'bytes=0-0'}) as partial:
                            status, headers = partial.status_code, partial.headers
                    else:
                        status, headers = response.status_code, response.headers
                except (httpx.HTTPError, asyncio.TimeoutError):
                    # Some video platforms reject probes but allow extractor access.
                    return url, {}, None
                if status in (301, 302, 303, 307, 308):
                    target = urljoin(url, headers.get('location', ''))
                    url = safe_link(target)
                    continue
                content_type = headers.get('content-type', '').split(';')[0].strip().lower()
                length = headers.get('content-length', '')
                size = int(length) if length.isdigit() and status == 200 else None
                return url, {'type': content_type, 'size': size}, status
        raise LinkMediaError('Too many redirects; maximum is six.')

    async def _sniff_binary_image(self, url):
        """Probe at most 32 response bytes; never use yt-dlp on raw pictures.

        Safe clients block private IPs; redirects are checked hop by hop.
        """
        current = safe_link(url)
        async with public_client(timeout=httpx.Timeout(12, connect=8)) as client:
            for _ in range(6):
                await self.s.web.validate(current)
                try:
                    async with client.stream('GET', current, headers={'Range':'bytes=0-31'}) as response:
                        if response.is_redirect:
                            location = response.headers.get('location')
                            if not location:
                                return False
                            current = safe_link(urljoin(current, location))
                            continue
                        if response.status_code >= 400:
                            return False
                        async for chunk in response.aiter_bytes(32):
                            data = chunk[:32]
                            return (data.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n',
                                                     b'GIF87a', b'GIF89a')) or
                                    (data[:4] == b'RIFF' and data[8:12] == b'WEBP'))
                        return False
                except (httpx.HTTPError, asyncio.TimeoutError):
                    return False
        return False

    async def _direct_image(self, url, folder, notify, *, referer=None):
        """Download a bounded JPEG/PNG/WebP/GIF and validate every redirect hop."""
        signatures = (('.jpg', lambda b: b.startswith(b'\xff\xd8\xff')),
                      ('.png', lambda b: b.startswith(b'\x89PNG\r\n\x1a\n')),
                      ('.webp', lambda b: b[:4] == b'RIFF' and b[8:12] == b'WEBP'),
                      ('.gif', lambda b: b[:6] in (b'GIF87a', b'GIF89a')))
        mime = {'image/jpeg': '.jpg', 'image/png': '.png',
                'image/webp': '.webp', 'image/gif': '.gif'}
        binary = {'application/octet-stream', 'binary/octet-stream',
                  'application/x-download', 'application/force-download', ''}
        photo_limit = self._setting('SCREEN_PHOTO_MAX_MB', 20, 2, 40) * 1024 * 1024
        limit = min(self.max_bytes, photo_limit) if self.screen else self.max_bytes
        current = safe_link(url)
        started = time.monotonic()
        headers = {'User-Agent': 'Mozilla/5.0 (compatible; MediaGuard/4.6)'}
        if public_referer(referer):
            headers['Referer'] = public_referer(referer)
        async with public_client(timeout=httpx.Timeout(45, connect=12), headers=headers) as client:
            for _ in range(7):
                await self.s.web.validate(current)
                async with client.stream('GET', current) as response:
                    if response.is_redirect:
                        location = response.headers.get('location')
                        if not location:
                            raise LinkMediaError('Image redirect has no destination.')
                        current = safe_link(urljoin(current, location))
                        continue
                    response.raise_for_status()
                    ctype = response.headers.get('content-type', '').split(';')[0].strip().lower()
                    if ctype not in mime and ctype not in binary:
                        raise LinkMediaError(f'URL does not return a supported public picture ({ctype[:50]}).')
                    total = (int(response.headers['content-length'])
                             if response.headers.get('content-length', '').isdigit() else None)
                    if total is not None and total > limit:
                        raise LinkMediaError('Image exceeds the permitted file size.')
                    tmp = folder / 'screen_photo.tmp'
                    downloaded = 0
                    signature = b''
                    try:
                        with tmp.open('wb') as out:
                            async for chunk in response.aiter_bytes(128 * 1024):
                                downloaded += len(chunk)
                                if downloaded > limit:
                                    raise LinkMediaError('Image exceeds the permitted file size.')
                                if len(signature) < 16:
                                    signature += chunk[:16 - len(signature)]
                                out.write(chunk)
                                elapsed = max(.01, time.monotonic() - started)
                                await notify({'stage':'downloading', 'downloaded':downloaded,
                                              'total':total, 'speed':downloaded / elapsed,
                                              'eta': ((total - downloaded) * elapsed / downloaded
                                                      if total and downloaded else None)})
                        if not downloaded:
                            raise LinkMediaError('Image is empty.')
                        actual = next((ext for ext, check in signatures if check(signature)), None)
                        if actual is None or (ctype in mime and actual != mime[ctype]):
                            raise LinkMediaError('Image signature does not match a supported format.')
                        target = folder / ('image' + actual)
                        tmp.replace(target)
                        return MediaResult(target, 'animation' if actual == '.gif' else 'photo',
                            urlsplit(current).path.rsplit('/', 1)[-1][:140] or 'Picture', current, downloaded)
                    except BaseException:
                        tmp.unlink(missing_ok=True)
                        raise
            raise LinkMediaError('Image exceeded six HTTPS redirects.')

    def _transfer_deadline(self):
        # Long downloads may run longer; /screen retains original deadlines.
        return min(3600, self.max_seconds) if not self.screen else min(self._setting('MEDIA_DIRECT_TIMEOUT_SECONDS', 1800, 300, 7200), self.max_seconds)

    async def _direct_video(self, url, folder, notify, *, referer=None):
        """Bounded direct-media transfer with HTTP Range recovery.

        Range resumes are honored only when the server returns a matching 206
        Content-Range. Authorization/DRM controls are never bypassed.
        Every redirect is validated by the existing public-network guard.
        """
        from .resumable_transfer_v600 import parse_content_range, transfer_statistics
        kinds = {'video/mp4': '.mp4', 'video/webm': '.webm',
                 'video/quicktime': '.mov', 'video/x-matroska': '.mkv',
                 'video/x-msvideo': '.avi', 'video/mp2t': '.ts', 'video/x-m4v': '.m4v'}
        binary = {'application/octet-stream', 'binary/octet-stream',
                  'application/x-download', 'application/force-download', ''}
        # Larger public, non-DRM single-file downloads may use up to four
        # independently validated HTTPS byte ranges. Other sources retain the
        # original sequential/resumable path without any change of quality.
        if os.getenv('PUBLIC_RANGE_PARALLEL', '1') == '1':
            from .parallel_transfer_v601 import (
                transfer_public_ranges, TransferUnusable, TransferAborted)
            try:
                accelerated = await transfer_public_ranges(
                    url=safe_link(url), folder=folder, max_bytes=self.max_bytes,
                    validate=self.s.web.validate, notify=notify,
                    referer=public_referer(referer),
                    connections=self._setting('PUBLIC_RANGE_CONNECTIONS', 4, 2, 6),
                    block_mb=self._setting('PUBLIC_RANGE_BLOCK_MB', 8, 2, 16),
                    min_mb=self._setting('PUBLIC_RANGE_MIN_MB', 24, 8, 128),
                    deadline=self._transfer_deadline())
            except TransferUnusable as exc:
                LOG.info('Segmented transfer safely declined; using serial HTTP: %s', exc)
                accelerated = None
            except TransferAborted as exc:
                raise LinkMediaError(str(exc)) from exc
            if accelerated is not None:
                signature = accelerated.path.open('rb').read(16)
                if accelerated.content_type in ('application/octet-stream',
                        'binary/octet-stream', 'application/x-download',
                        'application/force-download', ''):
                    if signature[4:8] == b'ftyp': suffix = '.mp4'
                    elif signature[:4] == bytes.fromhex('1a45dfa3'): suffix = '.mkv'
                    elif signature[:4] == b'RIFF': suffix = '.avi'
                    elif signature[:1] == b'\x47': suffix = '.ts'
                    else:
                        accelerated.path.unlink(missing_ok=True)
                        raise LinkMediaError('Public download is not recognized as video.')
                else:
                    suffix = {'video/mp4':'.mp4', 'video/webm':'.webm',
                              'video/quicktime':'.mov', 'video/x-matroska':'.mkv',
                              'video/x-msvideo':'.avi', 'video/mp2t':'.ts',
                              'video/x-m4v':'.m4v'}[accelerated.content_type]
                destination = folder / ('video' + suffix)
                accelerated.path.replace(destination)
                return MediaResult(destination, 'video',
                    urlsplit(accelerated.url).path.rsplit('/',1)[-1][:140] or 'Video',
                    accelerated.url, accelerated.size)
        started, downloaded, total = time.monotonic(), 0, None
        last_progress_notice = 0.0  # MG_MEDIA_V6264
        current = safe_link(url)
        headers = {'User-Agent': 'Mozilla/5.0 (compatible; MediaGuard/6.0)'}
        if public_referer(referer):
            headers['Referer'] = public_referer(referer)
        destination = None
        suffix = None
        attempts = 0
        try:
            async with public_client(timeout=httpx.Timeout(55, connect=12), headers=headers) as client:
                while attempts < 4:
                    if time.monotonic() - started > self._transfer_deadline():
                        raise LinkMediaError('Video transfer exceeded its time limit.')
                    attempts += 1
                    hop = safe_link(current)
                    retryable = False
                    # Preserve a partial body only if the server acknowledges Range.
                    req_headers = {'Range': f'bytes={downloaded}-'} if downloaded else {}
                    try:
                        for _ in range(7):
                            await self.s.web.validate(hop)
                            async with client.stream('GET', hop, headers=req_headers) as response:
                                if response.is_redirect:
                                    location = response.headers.get('location')
                                    if not location:
                                        raise LinkMediaError('Video redirect has no target address.')
                                    hop = safe_link(urljoin(hop, location))
                                    continue
                                status_code = getattr(response, 'status_code', 200)
                                if status_code in (401, 403, 402, 451):
                                    raise LinkMediaError('Media access is restricted; use an authorized, downloadable source.')
                                response.raise_for_status()
                                ctype = response.headers.get('content-type', '').split(';')[0].strip().lower()
                                extension = Path(urlsplit(hop).path).suffix.lower()
                                if ctype in kinds:
                                    resolved_suffix = kinds[ctype]
                                elif ctype in binary:
                                    resolved_suffix = (extension if extension in
                                        ('.mp4', '.webm', '.mov', '.mkv', '.avi', '.m4v', '.ts') else '.mp4')
                                else:
                                    raise LinkMediaError('URL does not contain a supported video (MIME: %s).' % ctype[:45])
                                if suffix is None:
                                    suffix = resolved_suffix
                                    destination = folder / ('video' + suffix)
                                elif suffix != resolved_suffix:
                                    raise LinkMediaError('Source format changed during transfer; aborting.')
                                content_range = parse_content_range(response.headers.get('content-range', ''))
                                if downloaded:
                                    if status_code == 206:
                                        if content_range is None or content_range[0] != downloaded:
                                            raise LinkMediaError('Server returned an inconsistent Range response.')
                                    elif status_code == 200:
                                        # The server ignored Range; restart from byte zero, never concatenate.
                                        downloaded, total = 0, None
                                        req_headers = {}
                                    else:
                                        raise LinkMediaError('Server does not support safe download resumption.')
                                elif status_code == 206 and (not content_range or content_range[0] != 0):
                                    raise LinkMediaError('Partial response did not begin at byte zero.')
                                length = response.headers.get('content-length', '')
                                remote_length = int(length) if length.isdigit() else None
                                if content_range and content_range[2] is not None:
                                    new_total = content_range[2]
                                elif status_code == 200:
                                    new_total = remote_length
                                else:
                                    new_total = None
                                if total is not None and new_total is not None and total != new_total:
                                    raise LinkMediaError('File size changed between retry attempts.')
                                total = new_total if new_total is not None else total
                                if (total is not None and total > self.max_bytes) or (
                                        downloaded + (remote_length or 0) > self.max_bytes):
                                    raise LinkMediaError('Video exceeds the configured file-size limit.')
                                with destination.open('ab' if downloaded else 'wb') as out:
                                    async for chunk in response.aiter_bytes(128 * 1024):
                                        downloaded += len(chunk)
                                        if time.monotonic() - started > self._transfer_deadline():
                                            raise LinkMediaError('Video transfer exceeded its time limit.')
                                        if downloaded > self.max_bytes:
                                            raise LinkMediaError('Video exceeds the configured file-size limit.')
                                        if (self.screen and downloaded % (16 * 1024 * 1024) < len(chunk)
                                                and shutil.disk_usage(folder).free < 256 * 1024 * 1024):
                                            raise LinkMediaError('Storage reserve reached during transfer; use /screen file.')
                                        out.write(chunk)
                                        now_progress = time.monotonic()
                                        if (now_progress - last_progress_notice >= 0.8
                                                or (total is not None and downloaded >= total)):
                                            last_progress_notice = now_progress
                                            speed, eta = transfer_statistics(downloaded, total, now_progress-started)
                                            await notify({'stage': 'downloading', 'downloaded': downloaded,
                                                          'total': total, 'speed': speed, 'eta': eta,
                                                          'retry': attempts - 1})
                                current = hop
                                if total is None or downloaded == total:
                                    if not downloaded:
                                        raise LinkMediaError('Video was empty.')
                                    signature = destination.open('rb').read(16)
                                    if ctype in binary and not (
                                            signature[4:8] == b'ftyp' or signature[:4] == b'\x1a\x45\xdf\xa3'
                                            or signature[:4] == b'RIFF' or signature[:1] == b'\x47'):
                                        raise LinkMediaError('Downloaded bytes are not a recognized video container.')
                                    if ctype in binary and signature[:4] == b'\x1a\x45\xdf\xa3' and suffix == '.mp4':
                                        renamed = destination.with_suffix('.mkv')
                                        destination.rename(renamed)
                                        destination = renamed
                                    return MediaResult(destination, 'video',
                                                       urlsplit(current).path.rsplit('/', 1)[-1][:140] or 'Video',
                                                       current, downloaded)
                                retryable = True
                                break
                        else:
                            raise LinkMediaError('Video redirected too many times.')
                    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                        retryable = True
                    if retryable and attempts < 4:
                        await notify({'stage': 'retry', 'downloaded': downloaded, 'total': total,
                                      'message': f'Recovering transfer ({attempts}/3)'})
                        await asyncio.sleep(min(2.0, attempts * .5))
                        continue
                    break
            raise LinkMediaError('Unable to complete video transfer after bounded retries.')
        except BaseException:
            if destination is not None:
                destination.unlink(missing_ok=True)
            raise

    async def retrieve(self, url, folder, notify):
        """Retrieve public photo or bounded video, reporting bytes/ETA if known."""
        if self.screen:
            return await self._retrieve(url, folder, notify)
        async with media_slot(self.s):
            return await self._retrieve(url, folder, notify)

    async def _retrieve(self, url, folder, notify, *, referer=None):
        async with self._slots:
            if shutil.disk_usage(folder).free < min(self.max_bytes + 120 * 1024 * 1024, 420 * 1024 * 1024):
                raise LinkMediaError('Insufficient free space for media processing.')
            url, metadata, status = (await self.resolve(url, referer=referer) if referer
                                     else await self.resolve(url))
            if status in (404, 410):
                raise LinkMediaError('The media address does not exist or is no longer available.')
            if status in (401, 403, 405, 406, 429) and _image_extension(url):
                return (await self._direct_image(url, folder, notify, referer=referer) if referer
                        else await self._direct_image(url, folder, notify))
            if status in (401, 403, 405, 406, 429) and _video_extension(url):
                return (await self._direct_video(url, folder, notify, referer=referer) if referer
                        else await self._direct_video(url, folder, notify))
            await notify({'stage': 'identified', 'source': urlsplit(url).hostname,
                          'size': metadata.get('size'), 'kind': metadata.get('type') or 'media'})
            if metadata.get('size') is not None and metadata['size'] > self.max_bytes:
                raise LinkMediaError(f'File is larger than the configured {human_size(self.max_bytes)} limit.')
            if metadata.get('type', '').startswith('image/') or _image_extension(url):
                return (await self._direct_image(url, folder, notify, referer=referer) if referer
                        else await self._direct_image(url, folder, notify))
            ctype = metadata.get('type', '')
            binary_types = ('application/octet-stream', 'binary/octet-stream',
                            'application/x-download', 'application/force-download')
            if (self.screen and ctype in binary_types and
                    not _image_extension(url) and not _video_extension(url) and
                    await self._sniff_binary_image(url)):
                return (await self._direct_image(url, folder, notify, referer=referer) if referer
                        else await self._direct_image(url, folder, notify))
            if (ctype in ('video/mp4', 'video/webm', 'video/quicktime',
                          'video/x-matroska', 'video/x-m4v', 'video/x-msvideo',
                          'video/mp2t', 'application/octet-stream',
                          'binary/octet-stream', 'application/x-download',
                          'application/force-download') or
                    _video_extension(url)):
                return (await self._direct_video(url, folder, notify, referer=referer) if referer
                        else await self._direct_video(url, folder, notify))
            if not self.screen and metadata.get('type') in ('text/html', 'application/xhtml+xml', ''):
                gallery = await self._html_gallery(url, folder, notify)
                if gallery is not None:
                    return gallery
            return await self._extract_video(url, folder, notify)

    async def screen_sources(self, url, folder, notify, *, fast=False, mega_selection=None):
        """Yield at most one downloaded movie at a time for a screen playlist.

        MEGA public folders are listed before transfer; HTML5 lists are likewise
        enumerated first. A platform extractor remains a single-video fallback.
        """
        if not self.screen:
            raise LinkMediaError('Sequential screen mode requires the screen downloader.')
        from .mega_media import is_mega_url, is_mega_folder_url, MegaMedia
        url = safe_link(url)
        if is_mega_url(url):
            from .mega_media import MegaUnavailable
            bridge = MegaMedia(self.max_bytes, self.max_items)
            if is_mega_folder_url(url) and mega_selection is None:
                raise LinkMediaError('Select the MEGA folder and playback scope using /screen HTTPS_URL.')
            # Listing is a separate phase: never claim a playlist was found before it succeeds.
            try:
                listing = await bridge.list(url, selection=mega_selection)
                if isinstance(listing, dict):
                    items, truncated = listing.get('items', []), bool(listing.get('truncated', False))
                elif isinstance(listing, tuple):
                    if not listing:
                        raise LinkMediaError('MEGA returned an empty catalogue.')
                    items = listing[0]
                    truncated = bool(listing[1]) if len(listing) > 1 else False
                else:
                    items, truncated = listing, False
                if not isinstance(items, list):
                    raise LinkMediaError('MEGA returned an invalid catalogue format.')
            except asyncio.CancelledError:
                raise
            except MegaUnavailable as exc:
                await notify({'stage': 'source_paused', 'reason': str(exc), 'code': exc.code})
                return
            photo_limit = self._setting('SCREEN_PHOTO_MAX_MB', 20, 2, 40) * 1024 * 1024
            mega_path = urlsplit(url).path.lower()
            explicit_file = '/file/' in mega_path or urlsplit(url).fragment.lower().startswith('!')
            candidates = [(item['index'], item) for item in items
                          if isinstance(item.get('size'), (int, float))
                          and 0 < item['size'] <= self.max_bytes
                          and (not _image_extension(str(item.get('name', '')))
                               or (bool(mega_selection and mega_selection.get('allow_photos')) and item['size'] <= photo_limit)
                               or (explicit_file and len(items) == 1 and item['size'] <= photo_limit))]
            if not candidates:
                raise LinkMediaError('No supported MEGA media was found within the configured size limit.')
            await notify({'stage':'collection', 'total_items':len(candidates),
                          'truncated':truncated, 'adapter':'MEGA/6.5.0'})
            used = 0
            shared_failures = 0
            for sequence, (ix, info) in enumerate(candidates, 1):
                if used + info['size'] > self.max_total_bytes:
                    await notify({'stage':'source_paused', 'total_items':len(candidates),
                                  'reason':'Configured playlist byte limit reached.', 'code':'LIMIT'})
                    break
                part = folder / f'item_{sequence:03d}'
                part.mkdir(parents=True, exist_ok=True)
                try:
                    async def progress(event):
                        await notify(dict(event, item_index=sequence, total_items=len(candidates)))
                    movie = await bridge.download(url, ix, part, progress, item_id=info.get('id'))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    reason = media_failure(exc)
                    code = exc.code if isinstance(exc, MegaUnavailable) else 'UPSTREAM'
                    shared_failures = shared_failures + 1 if code in ('NETWORK', 'UPSTREAM') else 0
                    LOG.warning('MEGA media %s/%s: code=%s error=%s', sequence, len(candidates),
                                code, type(exc).__name__)
                    shutil.rmtree(part, ignore_errors=True)
                    if code in ('QUOTA','RATE_LIMIT','DEPENDENCY','INVALID_KEY','INVALID_LINK') or shared_failures >= 2:
                        await notify({'stage':'source_paused', 'total_items':len(candidates),
                                      'reason':reason, 'code':code})
                        break
                    await notify({'stage':'item_skipped', 'item_index':sequence,
                                  'total_items':len(candidates), 'reason':reason})
                    continue
                shared_failures = 0
                used += movie.size
                yield movie
            return

        # Probe YouTube's public single-file MP4 only when progressive mode is
        # enabled. DASH/separate A/V sources always fall back to the standard
        # 720p-capable full downloader. Fast mode explicitly permits 360p.
        domain = (urlsplit(url).hostname or '').lower()
        progressive_enabled = os.getenv('SCREEN_PROGRESSIVE_AUTO', '0') == '1'
        if (fast or progressive_enabled) and domain in (
                'youtu.be','www.youtu.be','youtube.com','www.youtube.com',
                'm.youtube.com','music.youtube.com'):
            from .progressive import (youtube_offer, ProgressiveMedia,
                                      ProgressiveUnavailable)
            min_height = (self._setting('SCREEN_PROGRESSIVE_FAST_MIN_HEIGHT', 360, 144, 720)
                          if fast else 720)
            session = None
            try:
                offer = await youtube_offer(url, max_bytes=self.max_bytes,
                                            max_seconds=self.max_seconds, min_height=min_height)
                from .screen_fast_v6258 import ScreenSpoolSession
                from .perf_guard_v62720 import repair_spool_fields  # MG_SPOOL_FIELDS_62720
                repair_spool_fields(ScreenSpoolSession)
                session = ScreenSpoolSession(self.s.config.data_dir, folder,
                            offer, max_bytes=self.max_bytes, notify=notify)
                await session.start()
                await notify({'stage':'buffering', 'title':offer['title'], 'quality':offer['height']})
                await session.wait_ready(minimum_bytes=self._setting(
                    'SCREEN_PROGRESSIVE_BUFFER_MB', 10, 2, 24)*1024*1024)
                from .call_media import probe_media
                probe = await probe_media(session.file)
                kinds = {entry.get('codec_type') for entry in probe.get('streams',())}
                if not {'video','audio'}.issubset(kinds):
                    raise ProgressiveUnavailable('Source is not a decodable audio-video MP4.')
                await notify({'stage':'collection', 'total_items':1})
                yield ProgressiveMedia(session)
                return
            except asyncio.CancelledError:
                if session:
                    await session.close()
                raise
            except (ProgressiveUnavailable, httpx.HTTPError, OSError, ValueError) as exc:
                LOG.info('Progressive path unavailable; standard video extraction follows (%s)', type(exc).__name__)
                if session:
                    await session.close()
        # Official YouTube host: skip a redundant HEAD/HTML roundtrip.
        # Retain the security gate (public DNS/address validation) and the
        # normal 720p-capable extractor; no cookies/DRM bypass.
        if domain in ('youtu.be','www.youtu.be','youtube.com','www.youtube.com',
                      'm.youtube.com','music.youtube.com'):
            await self.s.web.validate(url)
            await notify({'stage':'extracting','source':'youtube'})
            result = await self._extract_video(url, folder, notify)
            items = result.items if isinstance(result, MediaBatch) else [result]
            for item in items:
                if item.kind == 'video':
                    yield item
            return
        # MG_SCREEN_STREAM_V6258: start public direct MP4 as soon as validated
        # audio/video bytes arrive. The full extractor remains the fallback.
        from .screen_fast_v6258 import is_direct_mp4, try_mp4, probe_public_offer
        if is_direct_mp4(url):
            live = await try_mp4(self, url, folder, notify)
            if live is not None:
                await notify({'stage':'collection', 'total_items':1})
                yield live
                return
        resolved, metadata, status = await self.resolve(url)
        if status in (404, 410):
            raise LinkMediaError('Media URL is no longer available.')
        if is_mega_url(resolved):
            async for item in iter_screen_sources(self.screen_sources(resolved, folder, notify, mega_selection=mega_selection)):
                yield item
            return
        # MG6134: YouTube is handled by its first-party extractor after a
        # progressive offer fails. Fetching full HTML first is redundant, slow
        # and can incorrectly classify thumbnails as candidate video sources.
        # This only removes the redundant HTML hop; it does not lower quality.
        if (urlsplit(resolved).hostname or '').lower() in (
                'youtube.com', 'www.youtube.com', 'm.youtube.com',
                'music.youtube.com', 'youtu.be', 'www.youtu.be'):
            await notify({'stage':'extracting', 'source':'youtube'})
            result = await self._extract_video(resolved, folder, notify)
            items = result.items if isinstance(result, MediaBatch) else [result]
            for item in items:
                if item.kind == 'video':
                    yield item
            return
        # CDNs may return MP4 with an opaque file path or a signed query.
        if metadata.get('type') in ('video/mp4', 'application/mp4') and not is_direct_mp4(resolved):
            live = await try_mp4(self, resolved, folder, notify)
            if live is not None:
                await notify({'stage':'collection', 'total_items':1})
                yield live
                return
        if metadata.get('type') in ('text/html', 'application/xhtml+xml'):
            # MG_SCREEN_REAL_SOURCE_62719: standard (complete) transfers avoid
            # ScreenSpoolSession announced_total bugs for HTML album entries.
            self._last_html_page = None
            videos = await self._html_video_sources(resolved)
            candidates = videos[:self.max_items]
            if candidates:
                LOG.info('SCREEN ALBUM INVENTORY | host=%s | candidates=%d | max_items=%d',
                         (urlsplit(resolved).hostname or '').lower(),len(candidates),self.max_items)
                await notify({'stage':'collection', 'total_items':len(candidates)})
                used = 0
                delivered = 0
                for sequence, candidate in enumerate(candidates, 1):
                    part = folder / f'item_{sequence:03d}'
                    part.mkdir(parents=True, exist_ok=True)
                    try:
                        async def progress(event):
                            await notify(dict(event, item_index=sequence,
                                              total_items=len(candidates)))
                        # Do not use try_mp4 here. Album items use the established
                        # guarded file downloader; this also isolates video files.
                        result = await retrieve_screen_video(
                            self, candidate, part, progress, referer=resolved)
                        raw_items = result.items if isinstance(result, MediaBatch) else [result]
                        seen_files = set()
                        ready = []
                        batch_total = len(raw_items)
                        for index, item in enumerate(raw_items, 1):
                            if item is None or item.kind != 'video':
                                continue
                            source_path = Path(item.file).resolve()
                            if source_path in seen_files:
                                continue
                            seen_files.add(source_path)
                            if not source_path.is_file() or not source_path.is_relative_to(part.resolve()):
                                raise LinkMediaError('HTML album returned a missing or unsafe file.')
                            size = source_path.stat().st_size
                            if not 0 < size <= self.max_bytes:
                                raise LinkMediaError('HTML album item exceeded its file limit.')
                            if used + size > self.max_total_bytes:
                                await notify({'stage':'source_paused',
                                    'total_items':len(candidates),
                                    'reason':'Configured playlist byte limit reached.',
                                    'code':'LIMIT'})
                                return
                            if batch_total > 1:
                                # Move every member of a batch to a distinct
                                # sibling directory. screen.py deletes each
                                # media.file.parent after playback.
                                unique_dir = folder / f'item_{sequence:03d}_video_{index:03d}'
                                unique_dir.mkdir(parents=True, exist_ok=True)
                                new_file = unique_dir / ('video' + source_path.suffix.lower())
                                await asyncio.to_thread(shutil.move,
                                                        str(source_path), str(new_file))
                                item = MediaResult(new_file, 'video', item.title,
                                                   item.source, size, item.duration)
                            ready.append(item)
                            used += size
                        if not ready:
                            raise LinkMediaError('Album entry has no valid video.')
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        reason = media_failure(exc)
                        LOG.warning('HTML playlist item %s/%s failed: %s: %s',
                                    sequence, len(candidates), type(exc).__name__, reason)
                        await notify({'stage':'item_skipped', 'item_index':sequence,
                                      'total_items':len(candidates), 'reason':reason})
                        shutil.rmtree(part, ignore_errors=True)
                        continue
                    LOG.info('SCREEN ALBUM READY | entry=%d/%d | videos=%d',
                             sequence, len(candidates), len(ready))
                    for item in ready:
                        delivered += 1
                        yield item
                LOG.info('SCREEN ALBUM SUMMARY | source_candidates=%d | videos_ready=%d',
                         len(candidates), delivered)
                if delivered:
                    return
        # Fall back to platform extraction only for video pages. Photos from
        # an HTML album cannot silently become an image slideshow.
        is_webpage = metadata.get('type') in ('text/html', 'application/xhtml+xml')
        if is_webpage:
            # Public episode pages supported by yt-dlp: a bounded metadata-only
            # probe may expose one multiplexed MP4. HLS/DASH/DRM never bypassed.
            offer = await probe_public_offer(resolved, max_bytes=self.max_bytes,
                                              max_seconds=self.max_seconds, fast=fast)
            if offer:
                live = await try_mp4(self, offer['url'], folder, notify,
                                      referer=resolved, offer=offer)
                if live is not None:
                    await notify({'stage':'collection','total_items':1})
                    yield live
                    return
            result = await self._extract_video(resolved, folder, notify)
        else:
            result = await self._retrieve(resolved, folder, notify)
        if isinstance(result, MediaBatch):
            for item in result.items:
                if item.kind == 'video' or (not is_webpage and item.kind in ('photo', 'animation')):
                    yield item
        elif not is_webpage or result.kind == 'video':
            yield result

    async def _html_picture_sources(self, url):
        """Reuse the bounded HTML already fetched for videos, avoiding a second GET."""
        cached = getattr(self, '_last_html_page', None)
        self._last_html_page = None
        if not cached or cached[0] != url:
            return []
        entries, _ = extract_gallery(cached[1], url, limit=self.max_items)
        return [safe_link(item) for item in entries if public_url(item) and not _video_extension(item)]

    async def _html_video_sources(self, url):
        """Fetch one small HTML page, never executing JS or scraping gated files."""
        await self.s.web.validate(url)
        try:
            async with public_client(timeout=httpx.Timeout(16, connect=9),
                                     headers={'User-Agent':'Mozilla/5.0'}) as client:
                async with client.stream('GET', url) as response:
                    if response.is_redirect or response.status_code >= 400:
                        return []
                    if response.headers.get('content-type', '').split(';')[0].lower() not in (
                            'text/html', 'application/xhtml+xml'):
                        return []
                    total = 0
                    parts = []
                    async for chunk in response.aiter_bytes(65536):
                        total += len(chunk)
                        if total > 1_000_000:
                            return []
                        parts.append(chunk)
            html = b''.join(parts).decode('utf-8', errors='replace')
        except (httpx.HTTPError, asyncio.TimeoutError):
            return []
        self._last_html_page = (url, html)
        sources = collect_video_candidates(html, url, self.max_items)
        return [safe_link(source) for source in sources if public_url(source)]

    @staticmethod
    def _gallery_thumbnail(item):
        """Detect unmistakably small downloaded previews in HTML galleries.

        Rejected thumbnails are not replaced with page artwork. Unknown image
        formats are left to the existing media validation instead.
        """
        if item.kind != 'photo':
            return False
        try:
            from PIL import Image
            with Image.open(item.file) as image:
                width, height = image.size
            return (min(width, height) < 180 or
                    (width * height < 250_000 and item.size < 48 * 1024))
        except (OSError, ValueError, ImportError):
            return False

    async def _html_gallery(self, url, folder, notify):
        """Extract explicitly marked HTML5 photo/video galleries, no JS bypass."""
        await self.s.web.validate(url)
        async with public_client(timeout=httpx.Timeout(12, connect=8),
                                     headers={'User-Agent': 'Mozilla/5.0'}) as client:
            try:
                async with client.stream('GET', url) as response:
                    if response.is_redirect or response.status_code >= 400:
                        return None
                    kind = response.headers.get('content-type', '').split(';')[0].lower()
                    if kind not in ('text/html', 'application/xhtml+xml'):
                        return None
                    parts, total = [], 0
                    async for chunk in response.aiter_bytes(65536):
                        total += len(chunk)
                        if total > 1_000_000:
                            return None
                        parts.append(chunk)
                html = b''.join(parts).decode('utf-8', errors='replace')
            except httpx.HTTPError:
                return None
        # Some mixed albums expose videos in player elements outside their
        # visible <figure> grid. Merge explicit public video sources into the
        # same download gallery, instead of silently sending only photographs.
        # Enumerate a bounded over-sample before limiting the collection, so
        # late HTML5 videos are not eclipsed by a grid of image previews.
        sources, truncated = extract_gallery(html, url, limit=self.max_items * 3)
        extras, extra_truncated = extract_video_links(html, url, limit=self.max_items * 3)
        candidates = list(dict.fromkeys(sources + extras))
        if len(candidates) > self.max_items:
            video_candidates = [u for u in candidates if _video_extension(u)]
            keep_video = video_candidates[:self.max_items]
            keep_photo = [u for u in candidates if u not in keep_video]
            selected = set(keep_video + keep_photo[:self.max_items - len(keep_video)])
            sources = [u for u in candidates if u in selected][:self.max_items]
            truncated = True
        else:
            sources = candidates
        truncated = truncated or extra_truncated
        if len(sources) < 2:
            return None
        await notify({'stage': 'collection', 'total_items': len(sources), 'truncated': truncated})
        items = []
        used = 0
        skipped_previews = 0  # MG_GALLERY_6269; count once per collection
        # Up to three concurrent downloads. Small batches avoid excess disk
        # consumption on Android while improving throughput for galleries.
        async def fetch_one(index, source):
            itemfolder = folder / f'gallery_{index:03d}'
            itemfolder.mkdir(parents=True, exist_ok=True)
            try:
                actual, meta, status = await self.resolve(source)
                if status is not None and status >= 400:
                    raise LinkMediaError(f'Media source returned HTTP {status}.')
                typ = str(meta.get('type') or '').split(';')[0].strip().lower()
                # HEAD is frequently disabled for ordinary public media CDNs.
                # Prefer an explicit image/video MIME; when HEAD failed, only
                # accept an unambiguous direct-media extension as fallback.
                binary = ('', 'application/octet-stream', 'binary/octet-stream',
                          'application/x-download', 'application/force-download')
                photo = typ.startswith('image/') or (typ in binary and _image_extension(actual))
                video = typ.startswith('video/') or (typ in binary and _video_extension(actual))
                if not photo and not video:
                    raise LinkMediaError('Source did not expose a supported image or video.')
                async def item_progress(event):
                    await notify(dict(event, item_index=index, total_items=len(sources)))
                return (await self._direct_image(actual, itemfolder, item_progress, referer=url)
                        if photo else
                        await self._direct_video(actual, itemfolder, item_progress, referer=url))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A failure is accounted for; don't silently report success
                # on a three-of-four gallery while hiding the fourth item.
                LOG.info('Gallery item %s/%s skipped: %s', index, len(sources), type(exc).__name__)
                await notify({'stage': 'item_skipped', 'item_index': index,
                              'total_items': len(sources), 'reason': media_failure(exc)})
                return None

        for offset in range(0, len(sources), 3):
            batch = list(enumerate(sources[offset:offset + 3], offset + 1))
            results = await asyncio.gather(*(fetch_one(index, source)
                                             for index, source in batch))
            for result in results:
                if result is None:
                    truncated = True
                    continue
                if await asyncio.to_thread(self._gallery_thumbnail, result):
                    result.file.unlink(missing_ok=True)
                    truncated = True
                    skipped_previews += 1
                    continue
                if result.size + used > self.max_total_bytes:
                    result.file.unlink(missing_ok=True)
                    truncated = True
                    continue
                items.append(result)
                used += result.size
                await notify({'stage': 'item_completed',
                              'completed': len(items), 'total_items': len(sources)})
            if used >= self.max_total_bytes:
                truncated = True
                break
        if skipped_previews:
            LOG.info('Gallery previews skipped (small dimensions): %d/%d', skipped_previews, len(sources))
        if not items:
            raise LinkMediaError('No usable original media found. Page may expose only thumbnails or protected media.')
        if len(items) == 1:
            return MediaBatch(items, url, truncated or len(items) < len(sources))
        return MediaBatch(items, url, truncated or len(items) < len(sources))

    async def _extract_video(self, url, folder, notify):
        command = [__import__('sys').executable, '-m', 'bot.link_worker', '--url', url,
                   '--output', str(folder), '--max-bytes', str(self.max_bytes),
                   '--max-seconds', str(self.max_seconds),
                   '--max-items', str(self.max_items),
                   '--max-total-bytes', str(self.max_total_bytes)]
        if self.screen:
            command.append('--single-video')
            # Optional operator-provided authenticated cookies, screen only.
            cookies = os.getenv('SCREEN_COOKIES_FILE', '').strip()
            if cookies:
                from .screen_long_v62882 import validated_cookies_file
                command.extend(['--screen-cookies-file', str(validated_cookies_file(cookies))])
            if os.getenv('SCREEN_FRAME_RATE') == '60':
                command.extend(['--fps-limit', '60'])
        folder = Path(folder).resolve()
        folder.mkdir(parents=True, exist_ok=True)
        command[command.index('--output') + 1] = str(folder)
        if self.screen and shutil.disk_usage(folder).free < 128*1024*1024:
            raise LinkMediaError('Insufficient free storage for a video call stream (128 MB required).')
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=str(Path(__file__).resolve().parent.parent), start_new_session=True,
            env=child_environment(), limit=262144)
        self._running.add(process)
        latest_error = ''
        stderr_tail = b''
        file_record = None
        last_activity = time.monotonic()
        last_stage = 'extracting'
        last_bytes = 0
        last_item = None
        async def stderr_reader():
            nonlocal stderr_tail
            # Native stderr can be a giant unterminated line. Keep draining it
            # independently with constant memory, without replacing JSON errors.
            while part := await process.stderr.read(8192):
                stderr_tail = (stderr_tail + part)[-8192:]
        stderr_task = asyncio.create_task(stderr_reader())
        try:
            deadline = time.monotonic() + (min(__import__('bot.screen_long_v62882', fromlist=['screen_extract_timeout']).screen_extract_timeout(), self.max_seconds) if self.screen else self._transfer_deadline())
            started_at = time.monotonic()
            while True:
                now = time.monotonic()
                remain = deadline - now
                if remain <= 0:
                    raise LinkMediaError('Extraction exceeded its time limit.')
                if now - last_activity > (240 if not self.screen and last_stage == 'processing' else 75):
                    raise LinkMediaError('Source inactivity exceeded 75 seconds. Try a direct public media link.')
                try:
                    line = await asyncio.wait_for(process.stdout.readline(), timeout=min(remain, 8))
                except asyncio.TimeoutError:
                    if process.returncode is not None:
                        # Descendants may inherit stdout even after the worker exited.
                        try: os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError: pass
                        continue
                    await notify({'stage': 'waiting', 'phase': last_stage,
                                  'elapsed': int(time.monotonic() - started_at)})
                    continue
                except ValueError as exc:
                    raise LinkMediaError('Extractor protocol line exceeded its limit.') from exc
                if not line:
                    break
                if len(line) > 262144:
                    raise LinkMediaError('Invalid metadata response from extractor.')
                try:
                    event = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(event, dict):
                    raise LinkMediaError('Invalid extractor event: expected an object.')
                stage = event.get('stage')
                if not isinstance(stage, str) or len(stage) > 64:
                    raise LinkMediaError('Invalid extractor event stage.')
                if stage != 'result' and len(line) > 20000:
                    raise LinkMediaError('Invalid progress response from extractor.')
                if stage == 'result':
                    file_record = event
                    last_activity = time.monotonic()
                elif stage == 'error':
                    latest_error = str(event.get('message', 'Media unavailable'))[:250]
                    last_activity = time.monotonic()
                else:
                    if stage != last_stage:
                        last_activity = time.monotonic()
                    last_stage = stage or last_stage
                    if stage == 'downloading':
                        current_item = event.get('item_index')
                        try:
                            current_bytes = max(0, int(event.get('downloaded') or 0))
                        except (TypeError, ValueError, OverflowError):
                            raise LinkMediaError('Invalid extractor progress counter.') from None
                        if current_item != last_item or current_bytes > last_bytes:
                            last_activity = time.monotonic()
                        last_item, last_bytes = current_item, current_bytes
                    elif stage in ('item_completed', 'identified', 'collection'):
                        last_activity = time.monotonic()
                    await notify(event)
            # Poll parent status independently of the pipe transports; otherwise
            # an exited worker with inherited stderr may never finish wait().
            while process.returncode is None:
                if time.monotonic() >= deadline:
                    raise LinkMediaError('Extraction exceeded its time limit.')
                await asyncio.sleep(.05)
            code = process.returncode
            try: os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            await asyncio.wait_for(process.wait(), 5)
            try:
                await asyncio.wait_for(asyncio.shield(stderr_task), 2)
            except asyncio.TimeoutError:
                pass
            if code or not file_record:
                from .errors import redact
                latest_error = media_failure(LinkMediaError(redact(latest_error or stderr_tail.decode(errors='replace')[-500:]))) if (latest_error or stderr_tail) else ''
                LOG.warning('LINK WORKER FAILED | exit=%s | detail=%s', code, latest_error or 'no result')
                if '403' in latest_error and ('forbidden' in latest_error.lower() or 'http error' in latest_error.lower()):
                    raise LinkMediaError('Remote host refused the request (HTTP 403). No media downloaded; access restrictions are not bypassed.')
                raise LinkMediaError('Download failed or this site is unsupported. ' + (latest_error[:180] if latest_error else ''))
            records = file_record.get('items')
            if not records:
                records = [file_record]
            if not isinstance(records, list):
                raise LinkMediaError('Invalid collection returned by media extractor.')
            items = []
            total = 0
            for record in records[:self.max_items]:
                if not isinstance(record, dict) or not isinstance(record.get('path'), str):
                    raise LinkMediaError('Invalid file record from media extractor.')
                path = Path(record['path']).resolve()
                if not path.is_relative_to(folder.resolve()) or not path.is_file():
                    raise LinkMediaError('The extractor returned an invalid output file.')
                size = path.stat().st_size
                if not 0 < size <= self.max_bytes or size + total > self.max_total_bytes:
                    raise LinkMediaError('Media exceeds the configured size limits.')
                total += size
                suffix = path.suffix.lower()
                kind = record.get('kind') or (
                    'photo' if suffix in ('.jpg', '.jpeg', '.png', '.webp') else
                    'video' if suffix in ('.mp4', '.mov', '.mkv', '.webm') else
                    'animation' if suffix == '.gif' else 'document')
                items.append(MediaResult(path, kind, str(record.get('title') or 'Media')[:170],
                                         url, size, record.get('duration')))
            if not items:
                raise LinkMediaError('The extractor returned no usable media.')
            if len(items) == 1:
                return items[0]
            return MediaBatch(items, url, bool(file_record.get('truncated')))
        finally:
            # Reap the entire child group on success, failure and cancellation.
            # Drain pipes after kill so a paused transport cannot block wait().
            try: os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            async def drain_stdout():
                while await process.stdout.read(8192):
                    pass
            drain = asyncio.create_task(drain_stdout())
            try:
                await asyncio.wait_for(asyncio.gather(process.wait(), drain, stderr_task,
                    return_exceptions=True), 5)
            except asyncio.TimeoutError:
                LOG.warning('LINK WORKER CLEANUP | pipe close timeout')
            finally:
                self._running.discard(process)
                for task in (drain, stderr_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(drain, stderr_task, return_exceptions=True)

    async def close(self):
        for process in list(self._running):
            if process.returncode is None:
                try: os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError: pass
        if self._running:
            await asyncio.gather(*(p.wait() for p in self._running), return_exceptions=True)


class ProgressNotice:
    """Rate-limited edits. Never invent ETAs without measured speed."""
    def __init__(self, message, prefix='DOWNLOAD'):
        self.message = message
        self.prefix = prefix
        self.last_edit = 0.0
        self.last_text = ''
        self._lock = asyncio.Lock()
        self._last_percent = None

    def describe(self, event):
        stage = str(event.get('stage') or 'working').lower()
        header = f'{self.prefix.lower()} · '
        def valid_number(value):
            try:
                result = float(value)
                return result if 0 <= result < 1e16 and __import__('math').isfinite(result) else None
            except (TypeError, ValueError, OverflowError):
                return None
        if stage == 'downloading':
            downloaded = valid_number(event.get('downloaded')) or 0.0
            total = valid_number(event.get('total'))
            speed = valid_number(event.get('speed'))
            eta = valid_number(event.get('eta'))
            # Derive speed only from ACTUAL byte differences, never an invented ETA.
            now = time.monotonic()
            key = (event.get('item_index'),event.get('total_items'))
            prior = getattr(self, '_transfer_sample', None)
            if prior and prior[0] == key and downloaded > prior[1] and now > prior[2] + .3:
                measured = (downloaded - prior[1]) / (now - prior[2])
                if not speed: speed = measured
            if not prior or prior[0] != key or now-prior[2] > .4:
                self._transfer_sample = (key, downloaded, now)
            if eta is None and total is not None and speed and speed > 0:
                eta = max(0.0, (total-downloaded)/speed)
            lines = [header+'downloading']
            ix, n = event.get('item_index'), event.get('total_items')
            if ix and n: lines.append(f'Item: {ix}/{n}')
            if total and total > 0:
                lines.append(f'Progress: {min(100.0, downloaded / total * 100):.1f}%')
                lines.append(f'Size: {human_size(downloaded)} / {human_size(total)}')
            else:
                lines.append(f'Downloaded: {human_size(downloaded)}')
            if speed and speed > 0: lines.append(f'Speed: {human_size(speed)}/s')
            lines.append(f'ETA: {time_label(eta)}')
            return '\n'.join(lines)
        if stage == 'collection':
            count = event.get('total_items','?')
            return f'{header}playlist ready\nItems: {count}\nStarting downloads in order.'
        if stage == 'item_skipped':
            return (f'{header}item skipped\nItem: {event.get("item_index","?")}/'
                    f'{event.get("total_items","?")}\n'
                    f'Reason: {str(event.get("reason") or "Media unavailable")[:170]}')
        if stage == 'source_paused':
            return f'{header}source unavailable\n{str(event.get("reason") or "Unavailable")[:170]}'
        if stage == 'identified':
            return f'{header}source found\nSize: {human_size(event.get("size"))}'
        if stage == 'buffering':
            return f'{header}buffering\nPreparing media for playback.'
        if stage == 'item_completed':
            return f'{header}item complete\nCompleted: {event.get("completed",0)}/{event.get("total_items","?")}'
        if stage == 'uploading':
            return f'{header}uploading\nSent: {event.get("completed",0)}/{event.get("total_items","?")}'
        if stage == 'waiting':
            return f'{header}waiting for source\nElapsed: {time_label(event.get("elapsed"))}'
        if stage == 'retry': return header+'retrying'
        if stage == 'processing': return header+'processing'
        return header + stage.replace('_',' ')

    async def __call__(self, event, force=False):
        text = self.describe(event)
        now = time.monotonic()
        # MG6273_SCREEN_PROGRESS: two-second screen cadence, unchanged /download cadence.
        interval = 2.0 if self.prefix == 'SCREEN' else 3.0
        if not force and event.get('stage') not in ('item_skipped', 'collection', 'source_paused') and now - self.last_edit < interval:
            return
        async with self._lock:
            if text == self.last_text:
                return
            try:
                # MG40_MEDIA_RECOVERY: status edits cannot block subprocess draining.
                if self.prefix == 'DOWNLOAD':
                    from .media_runtime_v62840 import submit_notice
                    submit_notice(self, self.message, text)
                else:
                    await self.message.edit_text(text)
            except Exception as exc:
                LOG.debug('Progress edit not delivered: %s', type(exc).__name__)
            self.last_edit, self.last_text = now, text

# MediaGuard V5.7.8 optional screen-page extraction.
from .screen_stability_v6273 import iter_items
from .media_upgrade_v578 import install_screen as _v578_install_screen
_v578_install_screen(globals())


# MEDIA_GUARD_SCREEN_RESILIENCE_V578 (additive, idempotent)
from .screen_resilience_v578 import install as _screen_v578_install
_screen_v578_install(LinkMedia)
del _screen_v578_install
