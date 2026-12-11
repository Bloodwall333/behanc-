"""Concurrent, integrity-checked public HTTPS byte-range video downloader.

Opt-in safe optimization for large direct media files. Nothing here accesses
DRM license endpoints, cookies, authenticated URLs or encryption keys.

Parallel mode runs only for responses supplying a known byte count, valid 206
Content-Range and a stable HTTP entity validator (strong ETag/Last-Modified).
Servers without these capabilities stay on the existing sequential downloader.
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import time
from urllib.parse import urljoin, urlsplit

import httpx
from .network_safety import public_client, public_https_url
from .resumable_transfer_v600 import parse_content_range, transfer_statistics

LOG = logging.getLogger('media_guard.parallel_transfer')
_ALLOWED = {'video/mp4', 'video/webm', 'video/quicktime', 'video/x-matroska',
            'video/x-msvideo', 'video/mp2t', 'video/x-m4v',
            'application/octet-stream', 'binary/octet-stream',
            'application/x-download', 'application/force-download', ''}


class TransferUnusable(Exception):
    """Source cannot safely use parallel ranges; fall back to serial transfer."""


class TransferAborted(Exception):
    """Server changed the file, restricted access, or exceeded resource limits."""


@dataclass(frozen=True)
class TransferResult:
    path: Path
    url: str
    size: int
    content_type: str
    connections: int


def _plan(total: int, block: int):
    if total < 1 or block < 1:
        raise ValueError('Invalid transfer size')
    return [(start, min(start + block - 1, total - 1))
            for start in range(0, total, block)]


def _entity(headers):
    etag = headers.get('etag', '').strip()
    if etag and not etag.lower().startswith('w/') and len(etag) < 256:
        return 'ETag', etag
    modified = headers.get('last-modified', '').strip()
    if modified and len(modified) < 256:
        return 'Last-Modified', modified
    return None


async def _request_range(client, url, start, end, validate, request_headers):
    """Yield an open response after every redirect has passed public validation."""
    candidate = url
    for _ in range(7):
        if not public_https_url(candidate):
            raise TransferAborted('Unsafe download URL')
        await validate(candidate)
        response = await client.send(
            client.build_request('GET', candidate, headers={**request_headers,
                'Range': f'bytes={start}-{end}'}), stream=True)
        if response.is_redirect:
            location = response.headers.get('location', '')
            await response.aclose()
            if not location:
                raise TransferUnusable('Source redirected without target')
            candidate = urljoin(candidate, location)
            continue
        return candidate, response
    raise TransferUnusable('Excessive redirects')


async def transfer_public_ranges(*, url, folder, max_bytes, validate, notify,
                                 referer=None, connections=4,
                                 block_mb=8, min_mb=24, deadline=480):
    """Return TransferResult, or None when the HTTP source requires serial GET.

    Chunk writes are disjoint and fixed-offset. A failed or canceled transfer
    deletes its partial file. The caller owns cleanup of a successful result.
    """
    connections = min(6, max(2, int(connections)))
    block_bytes = max(2, min(16, int(block_mb))) * 1024 * 1024
    min_bytes = max(8, min(128, int(min_mb))) * 1024 * 1024
    if not public_https_url(url):
        raise TransferAborted('Only public HTTPS sources are allowed')
    base = {'User-Agent': 'Mozilla/5.0 (compatible; MediaGuard/6.1)',
            'Accept': 'video/*,application/octet-stream;q=0.7'}
    if referer and public_https_url(referer):
        base['Referer'] = referer
    started = time.monotonic()
    async with public_client(timeout=httpx.Timeout(55, connect=12), headers=base,
                             limits=httpx.Limits(max_connections=connections+2)) as client:
        # GET one byte to verify range semantics. Do NOT download the whole file
        # speculatively: 200 means the server ignored the range request.
        destination, response = await _request_range(client, url, 0, 0, validate, {})
        try:
            if response.status_code in (401, 402, 403, 451):
                raise TransferAborted('Source requires authorization or is restricted')
            if response.status_code != 206:
                return None
            range_meta = parse_content_range(response.headers.get('content-range', ''))
            entity = _entity(response.headers)
            media_type = response.headers.get('content-type','').split(';')[0].strip().lower()
            if (not range_meta or range_meta[0:2] != (0, 0) or
                    range_meta[2] is None or not entity or media_type not in _ALLOWED):
                return None
            total = range_meta[2]
            if total < min_bytes:
                return None
            if total > max_bytes:
                raise TransferAborted('Source media exceeds configured download size')
            if response.headers.get('content-length') not in ('1', None):
                return None
            initial = bytearray()
            async for piece in response.aiter_bytes(8):
                initial.extend(piece)
                if len(initial) > 1:
                    return None
            if len(initial) != 1:
                return None
        finally:
            await response.aclose()
        # Once validated, use pre-sized file with independent fixed-offset writes.
        path = folder / 'video.parallel.tmp'
        plan = _plan(total, block_bytes)
        limiter = asyncio.Semaphore(connections)
        lock = asyncio.Lock()
        transferred = 0
        last_notice = 0.0
        fd = None
        success = False
        tasks = []
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
            os.ftruncate(fd, total)

            async def segment(start, end):
                nonlocal transferred, last_notice
                async with limiter:
                    for retry in range(3):
                        current = start
                        try:
                            final, stream = await _request_range(
                                client, destination, start, end, validate,
                                {'If-Range': entity[1]})
                            try:
                                if stream.status_code in (401, 402, 403, 429, 451):
                                    raise TransferAborted('Source restricted or rate-limited a range')
                                if stream.status_code != 206:
                                    raise TransferUnusable('Source no longer honors byte ranges')
                                remote = parse_content_range(stream.headers.get('content-range', ''))
                                if remote != (start, end, total):
                                    raise TransferUnusable('Inconsistent content range during transfer')
                                new_entity = _entity(stream.headers)
                                if new_entity and new_entity != entity:
                                    raise TransferUnusable('File revision changed during transfer')
                                if stream.headers.get('content-type','').split(';')[0].strip().lower() != media_type:
                                    raise TransferUnusable('Source MIME type changed during transfer')
                                length = stream.headers.get('content-length')
                                if length is not None and length.isdigit() and int(length) != end-start+1:
                                    raise TransferUnusable('Unexpected segment length')
                                async for blob in stream.aiter_bytes(256 * 1024):
                                    if not blob:
                                        continue
                                    if time.monotonic()-started > deadline:
                                        raise TransferAborted('Transfer deadline exceeded')
                                    if current + len(blob) > end + 1:
                                        raise TransferUnusable('Source delivered bytes beyond requested range')
                                    # No sharing a seek cursor; offsets are explicit.
                                    written = os.pwrite(fd, blob, current)
                                    if written != len(blob):
                                        raise TransferAborted('Short disk write')
                                    current += written
                                    async with lock:
                                        transferred += written
                                        now = time.monotonic()
                                        if now - last_notice >= .9:
                                            last_notice = now
                                            rate, eta = transfer_statistics(
                                                transferred, total, now-started)
                                            await notify({'stage':'downloading',
                                                'downloaded':min(total,transferred),
                                                'total':total, 'speed':rate,
                                                'eta':eta, 'connections':connections,
                                                'transfer_mode':'parallel'})
                                if current != end+1:
                                    raise httpx.ReadError('Incomplete byte-range body')
                            finally:
                                await stream.aclose()
                            return
                        except (httpx.TimeoutException, httpx.NetworkError,
                                httpx.RemoteProtocolError):
                            # Retrying the whole range means already-written bytes
                            # will be counted twice unless we remove their progress.
                            async with lock:
                                transferred = max(0, transferred-(current-start))
                            if retry >= 2:
                                raise TransferUnusable('Repeated range connection failure')
                            await asyncio.sleep(.4 * (retry+1))
            tasks = [asyncio.create_task(segment(start, end)) for start, end in plan]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            os.fsync(fd)
            if os.stat(path).st_size != total:
                raise TransferUnusable('Final file length mismatch')
            await notify({'stage':'downloading', 'downloaded':total, 'total':total,
                          'speed':round(total/max(.01, time.monotonic()-started), 1),
                          'eta':0, 'connections':connections, 'transfer_mode':'parallel'})
            success = True
            return TransferResult(path, destination, total, media_type, connections)
        finally:
            if fd is not None:
                os.close(fd)
            # Successful transfer ownership goes to the caller. On any failure,
            # including cancellation, never leave the incomplete sparse file.
            if not success:
                path.unlink(missing_ok=True)
