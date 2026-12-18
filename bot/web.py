"""Bounded public HTTPS requests, with redirect and address validation."""
import asyncio
import ipaddress
import json
import logging
import os
import socket
import time
from urllib.parse import urlsplit, urljoin
import httpx
from .network_safety import public_https_url, public_address, public_client, UnsafeAddress
from .wikimedia_guard_v6273 import contact_agent as _contact_agent

class SourceUnavailable(RuntimeError):
    pass


LOGGER = logging.getLogger('media_guard.web')


def _retry_attempts():
    """Conservative bound; only idempotent requests may be retried."""
    try:
        return max(1, min(4, int(os.getenv('WEB_RETRY_ATTEMPTS', '3'))))
    except ValueError:
        return 3


def _retry_delay(exc, attempt):
    """Respect short server Retry-After hints, never block a worker for minutes."""
    if isinstance(exc, httpx.HTTPStatusError):
        value = exc.response.headers.get('retry-after', '')
        if value.isdecimal():
            return min(3.0, max(0.1, float(value)))
    return min(2.0, 0.35 * (2 ** (attempt - 1)))


def _retryable(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 429:
            # Do not hammer a source whose rate-limit window exceeds our
            # short retry budget. Return its error to the caller instead.
            value = exc.response.headers.get('retry-after', '')
            return not value.isdecimal() or int(value) <= 3
        return status in (500, 502, 503, 504)
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout,
                            httpx.ReadError, httpx.ReadTimeout,
                            httpx.WriteError, httpx.WriteTimeout,
                            httpx.RemoteProtocolError, httpx.PoolTimeout))

def public_url(url):
    return public_https_url(url)

class Web:
    def __init__(self, client=None, resolve_hosts=True):
        self.client = client
        self.owned = client is None
        self.resolve_hosts = resolve_hosts
        self.slots = asyncio.Semaphore(8)
        # Only successful, public DNS pre-checks are cached briefly. The secure
        # transport always performs its own fresh DNS validation at TCP connect.
        self._dns_ok = {}
        self._dns_ttl = 12.0
        self._dns_locks = {}  # locks are short-lived DNS lookup coordinators

    async def open(self):
        if self.client is None:
            self.client = public_client(allow_compressed=True, timeout=httpx.Timeout(25, connect=12),
                headers={'User-Agent': _contact_agent() or 'MediaGuardBot/4.6 (public RSS and Wikimedia reader)',
                         'Accept-Encoding': 'gzip, deflate'},
                limits=httpx.Limits(max_connections=12, max_keepalive_connections=8))

    async def close(self):
        if self.client and self.owned:
            await self.client.aclose()

    async def validate(self, url):
        if not public_url(url):
            raise SourceUnavailable('The source supplied an invalid public HTTPS address.')
        if self.resolve_hosts:
            host = urlsplit(url).hostname
            now = time.monotonic()
            if self._dns_ok.get(host, 0) > now:
                return
            # MG_PERF_DNS_SINGLEFLIGHT_62727: concurrent callers share one DNS lookup per host.
            if len(self._dns_locks) > 256:
                self._dns_locks = {key: lock for key, lock in self._dns_locks.items()
                                   if lock.locked() or self._dns_ok.get(key, 0) > now}
            lock = self._dns_locks.setdefault(host, asyncio.Lock())
            async with lock:
                now = time.monotonic()
                if self._dns_ok.get(host, 0) > now:
                    return
                try:
                    entries = await asyncio.wait_for(asyncio.to_thread(socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM), 12)
                except (OSError, asyncio.TimeoutError) as exc:
                    self._dns_ok.pop(host, None)
                    raise SourceUnavailable('Public DNS lookup failed or timed out.') from exc
                if not entries or any(not public_address(e[4][0]) for e in entries):
                    self._dns_ok.pop(host, None)
                    raise SourceUnavailable('The source resolved to a non-public network address.')
                if len(self._dns_ok) >= 256:
                    self._dns_ok = {key: ttl for key, ttl in self._dns_ok.items() if ttl > now}
                    if len(self._dns_ok) >= 256:
                        self._dns_ok.clear()
                self._dns_ok[host] = now + self._dns_ttl

    async def _read(self, url, *, params=None, headers=None, limit=2_000_000, target=None, method='GET', data=None):
        method = method.upper()
        # Mutating requests are never replayed. Retry only transient transport
        # failures and retryable HTTP codes for GET/HEAD, not 401/403/404.
        attempts = _retry_attempts() if method in ('GET', 'HEAD') and data is None else 1
        try:
            async with asyncio.timeout(90):
                for attempt in range(1, attempts + 1):
                    try:
                        return await self._read_inner(url, params=params, headers=headers, limit=limit,
                                                      target=target, method=method, data=data)
                    except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                        if attempt >= attempts or not _retryable(exc):
                            raise
                        delay = _retry_delay(exc, attempt)
                        LOGGER.warning('Public request transient failure; retry %d/%d in %.2fs (%s)',
                                       attempt, attempts, delay, type(exc).__name__)
                        await asyncio.sleep(delay)
        except UnsafeAddress as exc:
            raise SourceUnavailable(str(exc)) from exc
        except asyncio.TimeoutError as exc:
            raise SourceUnavailable('The source exceeded the request time budget.') from exc

    async def _read_inner(self, url, *, params=None, headers=None, limit=2_000_000, target=None, method='GET', data=None):
        await self.open()
        async with self.slots:
            # Some publishers use CDN, language and canonical-host redirects.
            # A hard limit plus a visited-set distinguish a chain from a loop.
            visited = set()
            for redirect_count in range(11):
                await self.validate(url)  # Revalidate every hop against SSRF.
                async with self.client.stream(method, url, params=params, headers=headers, json=data) as response:
                    effective_url = str(response.url)
                    if effective_url in visited:
                        raise SourceUnavailable('The publisher returned a redirect loop.')
                    visited.add(effective_url)
                    # httpx 0.28 is_redirect is True for every 3xx, including 304 Not Modified.
                    if response.is_redirect and response.status_code != 304 and response.headers.get('location'):
                        if redirect_count >= 10:
                            raise SourceUnavailable('The publisher exceeded the limit of 10 HTTPS redirects.')
                        location = response.headers.get('location', '')
                        if not location:
                            raise SourceUnavailable('The publisher redirected without a Location header.')
                        destination = urljoin(effective_url, location)
                        # Check before the next request; no downgrades/private URLs.
                        if not public_url(destination):
                            raise SourceUnavailable('The publisher redirected to a non-public HTTPS address.')
                        if destination in visited:
                            raise SourceUnavailable('The publisher returned a redirect loop.')
                        if urlsplit(destination).hostname != urlsplit(effective_url).hostname and headers:
                            headers = {k: v for k, v in headers.items()
                                       if k.lower() not in ('authorization', 'cookie', 'proxy-authorization', 'x-api-key')}
                        if urlsplit(destination).hostname != urlsplit(effective_url).hostname and data is not None:
                            raise SourceUnavailable('Cross-host redirects cannot forward a private request body.')
                        url = destination
                        params = None
                        if response.status_code == 303 and method != 'HEAD' or response.status_code in (301, 302) and method == 'POST':
                            method, data = 'GET', None
                        continue
                    if response.status_code == 304:
                        return b'', dict(response.headers), 304
                    response.raise_for_status()
                    # Content-Length measures *compressed* bytes for gzip.
                    # The decoded output is bounded below while streaming.
                    encoding = response.headers.get('content-encoding', 'identity').lower()
                    length = response.headers.get('content-length', '')
                    if encoding in ('identity', '') and length.isdigit() and int(length) > limit:
                        raise SourceUnavailable('The source file exceeds the configured transfer limit.')
                    body = bytearray()
                    total = 0
                    # MG_PERF_DISK_OFFLOAD_62727: bounded, batched disk writes off the event loop.
                    stream = await asyncio.to_thread(target.open, 'wb') if target else None
                    disk_buffer = bytearray()
                    try:
                        async for chunk in response.aiter_bytes(65536):
                            total += len(chunk)
                            if total > limit:
                                raise SourceUnavailable('The source file exceeds the configured transfer limit.')
                            if stream:
                                disk_buffer.extend(chunk)
                                if len(disk_buffer) >= 524288:
                                    await asyncio.to_thread(stream.write, bytes(disk_buffer))
                                    disk_buffer.clear()
                            else:
                                body.extend(chunk)
                        if stream and disk_buffer:
                            await asyncio.to_thread(stream.write, bytes(disk_buffer))
                    finally:
                        if stream:
                            await asyncio.to_thread(stream.close)
                    return bytes(body), dict(response.headers), response.status_code
            raise SourceUnavailable('The publisher could not be reached after redirects.')

    async def bytes(self, url, **kwargs):
        return await self._read(url, **kwargs)

    async def json(self, url, **kwargs):
        raw, _, _ = await self._read(url, **kwargs)
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise SourceUnavailable('the source returned invalid JSON') from exc

    async def download(self, url, path, limit):
        try:
            _, headers, _ = await self._read(url, target=path, limit=limit)
            if not path.exists() or not path.stat().st_size:
                raise SourceUnavailable('A fonte retornou um arquivo vazio.')
            return headers
        except BaseException:
            path.unlink(missing_ok=True)
            raise
