"""Progressive local MP4 spool with strict buffer readiness and early fallback.

Only public HTTPS, single-file video+audio MP4 with front-loaded `moov` is
eligible. A short-lived, loopback-only HTTP endpoint streams bytes already on
disk while receiving later bytes. No FFmpeg external network access is needed.
The normal high-quality downloader remains the fallback for DASH, HLS,
non-faststart MP4, unsupported codecs and network interruptions.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit

import httpx
from .network_safety import public_client, public_https_url, child_environment

LOG = logging.getLogger('media_guard.progressive')


class ProgressiveUnavailable(ValueError):
    pass


def has_faststart_mp4(path, *, max_scan=16 * 1024 * 1024):
    """True only when a complete moov atom precedes mdat in buffered bytes."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size < 16:
        return False
    with path.open('rb') as f:
        end = min(path.stat().st_size, max_scan)
        pos = 0
        saw_ftyp = False
        while pos + 8 <= end:
            f.seek(pos)
            header = f.read(16)
            size = int.from_bytes(header[:4], 'big')
            tag = header[4:8]
            header_len = 8
            if size == 1:
                if len(header) < 16:
                    return False
                size = int.from_bytes(header[8:16], 'big')
                header_len = 16
            if size < header_len or pos + size > end:
                return False
            if pos == 0 and tag != b'ftyp':
                return False
            if tag == b'ftyp':
                saw_ftyp = True
            elif tag == b'mdat':
                return False
            elif tag == b'moov' and saw_ftyp:
                return True
            pos += size
    return False


async def youtube_offer(url, *, max_bytes, max_seconds, min_height=360):
    cmd = [__import__('sys').executable, '-m', 'bot.progressive_probe',
           '--url', url, '--max-bytes', str(max_bytes), '--max-seconds', str(max_seconds),
           '--min-height', str(min_height)]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
          stderr=asyncio.subprocess.DEVNULL, env=child_environment(),
          cwd=str(Path(__file__).resolve().parent.parent), start_new_session=True)
    try:
        # A slow/unsupported progressive offer must not prevent the normal
        # high-quality DASH downloader from starting. Configurable bounded wait.
        try:
            deadline = int(os.getenv('SCREEN_PROGRESSIVE_PROBE_TIMEOUT', '8'))
        except ValueError:
            deadline = 12
        deadline = min(45, max(8, deadline))
        out, _ = await asyncio.wait_for(proc.communicate(), deadline)
        if proc.returncode != 0 or len(out) > 16_000:
            raise ProgressiveUnavailable('No compatible progressive MP4 was identified.')
        info = json.loads(out)
        if not isinstance(info, dict) or not public_https_url(info.get('url')):
            raise ProgressiveUnavailable('The source uses a format requiring full preparation.')
        return info
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill(); await proc.wait()
        raise
    except (asyncio.TimeoutError, ValueError, json.JSONDecodeError) as exc:
        raise ProgressiveUnavailable('Progressive metadata is unavailable.') from exc
    finally:
        if proc.returncode is None:
            proc.kill(); await proc.wait()


class ProgressiveSession:
    def __init__(self, root, folder, offer, *, max_bytes, notify=None):
        self.root = Path(root).resolve()
        self.folder = Path(folder).resolve()
        self.offer = offer
        self.max_bytes = max_bytes
        self.notify = notify
        self.file = self.folder / 'progressive.mp4'
        self.size = 0
        self.finished = False
        self.last_progress = time.monotonic()
        self.error = None
        self.server = None
        self.download_task = None
        self.url = ''
        self._token = secrets.token_hex(24)
        self._cond = asyncio.Condition()
        self._manifest = self.root / 'progressive_access' / f'{self._token}.json'
        self._closed = False

    async def start(self):
        if not self.folder.is_relative_to(self.root):
            raise ProgressiveUnavailable('Invalid stream directory.')
        self.folder.mkdir(parents=True, exist_ok=True)
        self.server = await asyncio.start_server(self._serve, host='127.0.0.1', port=0,
                                                 limit=8192)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f'http://127.0.0.1:{port}/{self._token}'
        self._manifest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {'url':self.url,'file':str(self.file),'created':time.time()}
        # Worker authenticates localhost URLs against this exact on-disk grant.
        fd = os.open(self._manifest, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd,'w') as fh:
                json.dump(payload, fh)
        except Exception:
            self._manifest.unlink(missing_ok=True)
            raise
        self.download_task = asyncio.create_task(self._download(), name='progressive_transfer')
        return self

    async def _download(self):
        """MG_SCREEN_CONTINUITY_62731: bounded, integrity-checked resumable spool.

        Resume only on explicit HTTP 206 from the same URL with exact byte
        start and stable total/validator. Invalid or restricted responses fail
        closed; partial bytes are never misrepresented as a complete file.
        """
        started = time.monotonic()
        url = self.offer['url']
        headers = {k: v for k, v in self.offer.get('headers', {}).items()
                   if k.lower() in ('user-agent', 'referer') and isinstance(v, str)}
        expected_total = None
        validator = None
        attempts = 0
        announced = 0
        try:
            if not public_https_url(url):
                raise ProgressiveUnavailable('Invalid public video source.')
            # A source may transiently disconnect. Retry only with a verified
            # Range response; never concatenate an unverified full response.
            async with public_client(timeout=httpx.Timeout(95, connect=12, read=75),
                                     headers=headers) as client:
                while True:
                    attempts += 1
                    offset = self.size
                    extra = {'Range': f'bytes={offset}-'} if offset else {}
                    if offset and validator:
                        extra['If-Range'] = validator
                    try:
                        async with client.stream('GET', url, headers=extra) as response:
                            if response.is_redirect:
                                raise ProgressiveUnavailable('Unexpected source redirect.')
                            if offset:
                                if response.status_code != 206:
                                    raise ProgressiveUnavailable('Source cannot safely resume its MP4.')
                                cr = response.headers.get('content-range', '')
                                import re
                                match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', cr)
                                if (match is None or int(match.group(1)) != offset
                                        or int(match.group(2)) < offset):
                                    raise ProgressiveUnavailable('Video resume Range mismatch.')
                                total = int(match.group(3))
                                if expected_total and total != expected_total:
                                    raise ProgressiveUnavailable('Source size changed during retry.')
                                expected_total = total
                            elif response.status_code != 200:
                                response.raise_for_status()
                                raise ProgressiveUnavailable('Source did not return a complete MP4.')
                            response.raise_for_status()
                            mime = response.headers.get('content-type', '').lower()
                            if not (mime.startswith('video/mp4') or mime.startswith('application/octet-stream')):
                                raise ProgressiveUnavailable('Progressive source is not MP4.')
                            new_validator = response.headers.get('etag') or response.headers.get('last-modified')
                            if validator and new_validator and validator != new_validator:
                                raise ProgressiveUnavailable('Source validator changed during retry.')
                            if not validator:
                                validator = new_validator
                            length = response.headers.get('content-length', '')
                            remote_length = int(length) if length.isdigit() else None
                            if not offset:
                                expected_total = remote_length
                                announced = remote_length or 0
                            elif expected_total is None:
                                expected_total = offset + remote_length if remote_length is not None else None
                            if expected_total and expected_total > self.max_bytes:
                                raise ProgressiveUnavailable('Progressive movie exceeds the file limit.')
                            if remote_length and offset + remote_length > self.max_bytes:
                                raise ProgressiveUnavailable('Progressive movie exceeds the file limit.')
                            # Offload slow PRoot filesystem writes; wake
                            # localhost readers only AFTER persisted bytes.
                            def append(chunk, *, first=False):
                                with self.file.open('wb' if first else 'ab') as out:
                                    out.write(chunk)
                                    out.flush()
                            async for chunk in response.aiter_bytes(256 * 1024):
                                if not chunk:
                                    continue
                                if self.size + len(chunk) > self.max_bytes:
                                    raise ProgressiveUnavailable('Progressive file exceeded the limit.')
                                await asyncio.to_thread(append, chunk, first=self.size == 0)
                                async with self._cond:
                                    self.size += len(chunk)
                                    self.last_progress = time.monotonic()
                                    self._cond.notify_all()
                                if (self.notify and time.monotonic() - started > 0.1
                                    and self.size % (4 * 1024 * 1024) < len(chunk)):
                                    # Dashboard edits must NEVER stall the media spool.
                                    previous = getattr(self, '_mg31_notice_task', None)
                                    if previous is None or previous.done():
                                        async def announce(payload):
                                            try:
                                                await asyncio.wait_for(self.notify(payload), timeout=5)
                                            except asyncio.CancelledError:
                                                raise
                                            except Exception as exc:
                                                LOG.debug('MG31 SCREEN | dashboard_noncritical | %s', type(exc).__name__)
                                        self._mg31_notice_task = asyncio.create_task(announce({
                                            'stage': 'downloading', 'downloaded': self.size,
                                            'total': announced or None,
                                            'speed': self.size / max(0.1, time.monotonic() - started)}))
                            if expected_total is not None and self.size != expected_total:
                                raise httpx.ReadError('Truncated transfer, retry with Range.')
                            break
                    except (httpx.TimeoutException, httpx.TransportError) as exc:
                        if (attempts >= 3 or not self.size
                                or time.monotonic() - started > 240):
                            raise ProgressiveUnavailable('The progressive transport did not recover.') from exc
                        LOG.warning('MG31 SCREEN | progressive_retry | attempt=%d | offset=%d',
                                    attempts, self.size)
                        await asyncio.sleep(min(4.0, 1.5 * attempts))
                        continue
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = ProgressiveUnavailable(f'Progressive transfer ended: {type(exc).__name__}.')
            LOG.warning('MG31 SCREEN | progressive_failed | reason=%s', type(exc).__name__)
        finally:
            async with self._cond:
                self.finished = True
                self._cond.notify_all()

    async def wait_ready(self, *, minimum_bytes=10*1024*1024, timeout=90, max_probe_bytes=20*1024*1024):
        deadline = time.monotonic() + timeout
        while True:
            if self.finished and self.error:
                raise ProgressiveUnavailable(str(self.error))
            if self.size >= min(minimum_bytes, max_probe_bytes):
                # A partially downloaded movie can be probed only if its
                # metadata is entirely before the first media data atom.
                if has_faststart_mp4(self.file):
                    return
                if self.size >= max_probe_bytes:
                    raise ProgressiveUnavailable('MP4 metadata is not available before media data.')
            if self.finished:
                if self.error:
                    raise ProgressiveUnavailable(str(self.error))
                if has_faststart_mp4(self.file):
                    return
                raise ProgressiveUnavailable('MP4 is not faststart-compatible.')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProgressiveUnavailable('Progressive buffering exceeded its startup limit.')
            async with self._cond:
                try:
                    await asyncio.wait_for(self._cond.wait(), min(2, remaining))
                except asyncio.TimeoutError:
                    pass

    async def _serve(self, reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            # No proxy, paths, arbitrary headers or destination parameters.
            if line not in (f'GET /{self._token} HTTP/1.1\r\n'.encode(),
                            f'GET /{self._token} HTTP/1.0\r\n'.encode()):
                writer.write(b'HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n')
                return
            for _ in range(30):
                header = await asyncio.wait_for(reader.readline(), timeout=5)
                if not header or header == b'\r\n':
                    break
                if len(header)>4096:
                    return
                if header.lower().startswith(b'range:') and b'bytes=0-' not in header.lower():
                    writer.write(b'HTTP/1.1 416 Range Not Satisfiable\r\nConnection: close\r\n\r\n')
                    return
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\n'
                         b'Transfer-Encoding: chunked\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n')
            await writer.drain()
            offset = 0
            with self.file.open('rb') as file:
                while not self._closed:
                    if offset < self.size:
                        file.seek(offset)
                        # MG_SCREEN_STABILITY_V6259: larger localhost bursts lower Python
                        # scheduler/pipe overhead at 720p30 without re-encoding.
                        chunk = file.read(min(512*1024, self.size-offset))
                        if chunk:
                            offset += len(chunk)
                            writer.write(f'{len(chunk):x}\r\n'.encode()+chunk+b'\r\n')
                            await asyncio.wait_for(writer.drain(), timeout=30)
                            continue
                    if self.finished:
                        break
                    async with self._cond:
                        await asyncio.wait_for(self._cond.wait(), timeout=120)
            writer.write(b'0\r\n\r\n')
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError, OSError, BrokenPipeError):
            pass
        finally:
            writer.close()
            try: await asyncio.wait_for(writer.wait_closed(), 1)
            except (OSError, asyncio.TimeoutError): pass

    async def close(self):
        if self._closed:
            return
        self._closed = True
        if self.download_task and not self.download_task.done():
            self.download_task.cancel()
            await asyncio.gather(self.download_task, return_exceptions=True)
        # MG_SCREEN_CONTINUITY_62731: abort any stale progress edit on close.
        notice_task = getattr(self, '_mg31_notice_task', None)
        if notice_task is not None and not notice_task.done():
            notice_task.cancel()
            await asyncio.gather(notice_task, return_exceptions=True)
        async with self._cond:
            self._cond.notify_all()
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        self._manifest.unlink(missing_ok=True)
        # Avoid selecting an abandoned partial progressive.mp4 during the
        # fallback yt-dlp scan of this directory.
        self.file.unlink(missing_ok=True)


class ProgressiveMedia:
    kind = 'video'
    progressive = True

    def __init__(self, session):
        self.session = session
        self.file = session.url
        self.probe_file = session.file
        self.title = session.offer['title']
        self.duration = session.offer['duration']
        self.source = 'youtube:progressive'
        self.size = session.size

    async def close(self):
        await self.session.close()


def local_progressive(path, root):
    """Worker-side capability verification; only manifest-authorized localhost."""
    from urllib.parse import urlsplit
    from .call_media import local_media
    value = str(path)
    parsed = urlsplit(value)
    if parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or not parsed.port or parsed.query or parsed.fragment:
        raise ValueError('Non-local progressive transport is forbidden.')
    token = parsed.path.removeprefix('/')
    if len(token)!=48 or any(c not in '0123456789abcdef' for c in token):
        raise ValueError('Invalid progressive capability.')
    filename = Path(root).resolve() / 'progressive_access' / f'{token}.json'
    if not filename.is_file():
        raise ValueError('Unknown progressive capability.')
    if filename.stat().st_mode & 0o077:
        raise ValueError('Progressive capability permissions are not private.')
    info = json.loads(filename.read_text())
    if info.get('url') != value or time.time()-float(info.get('created',0)) > 21600:
        raise ValueError('Invalid or expired progressive capability.')
    probe_file = local_media(info['file'], root)
    if probe_file.suffix.lower() != '.mp4':
        raise ValueError('Invalid progressive media container.')
    return value, probe_file
