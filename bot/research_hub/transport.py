"""Bounded, DNS-pinned public HTTPS; circuit breakers and no protection bypass."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import random
import time
from urllib.parse import urlsplit, urljoin
import httpx

from ..network_safety import public_client, public_https_url, UnsafeAddress


class Unavailable(RuntimeError):
    def __init__(self, reason, retry_at=0):
        self.reason, self.retry_at = reason, retry_at
        super().__init__(reason)


@dataclass
class Document:
    status: int
    body: bytes
    headers: dict
    url: str

    def json(self):
        return json.loads(self.body)


def retry_seconds(headers, default=900):
    value = headers.get("retry-after", "")
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            delay = default
    return max(1, min(86400, delay))


class HTTP:
    def __init__(self, store, settings, client=None):
        self.store, self.settings, self.client = store, settings, client
        self.owned = client is None
        self.slots = asyncio.Semaphore(settings.http_concurrency)
        self.host_locks = defaultdict(asyncio.Lock)
        self.next_at = {}
        self.circuits = {}
        self.failures = defaultdict(int)

    async def open(self):
        if self.client is None:
            self.client = public_client(allow_compressed=True,
                timeout=httpx.Timeout(self.settings.request_timeout, connect=5),
                headers={"User-Agent": "MediaGuardResearch/5.8 (public-source research)", "Accept-Encoding": "gzip, deflate"})

    async def close(self):
        if self.client and self.owned:
            await self.client.aclose()

    async def _cooldown(self, host, seconds, reason):
        until = time.time() + seconds
        self.circuits[host] = {"until": until, "reason": reason}
        await self.store.cache_put("host:" + host, self.circuits[host], seconds)

    async def request(self, url, *, method="GET", data=None, files=None, headers=None, limit=900_000, redirects=5):
        await self.open()
        method = method.upper()
        if method not in {"GET", "HEAD", "POST"}:
            raise Unavailable("unsupported_method")
        visited = set()
        for hop in range(redirects + 1):
            if not public_https_url(url):
                raise Unavailable("unsafe_address")
            if url in visited:
                raise Unavailable("redirect_loop")
            visited.add(url)
            host = urlsplit(url).hostname.lower()
            circuit = self.circuits.get(host) or await self.store.cache_get("host:" + host)
            if circuit and circuit["until"] > time.time():
                raise Unavailable(circuit["reason"], circuit["until"])
            async with self.host_locks[host]:
                circuit = self.circuits.get(host)
                if circuit and circuit["until"] > time.time():
                    raise Unavailable(circuit["reason"], circuit["until"])
                wait = self.next_at.get(host, 0) - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                result = None
                for attempt in range(2 if method in {"GET", "HEAD"} else 1):
                    try:
                        async with self.slots, asyncio.timeout(self.settings.request_timeout + 2):
                            async with self.client.stream(method, url, data=data, files=files, headers=headers, follow_redirects=False) as response:
                                body = bytearray()
                                if response.status_code not in {403, 429}:
                                    async for block in response.aiter_bytes(chunk_size=16384):
                                        if len(body) + len(block) > limit:
                                            raise Unavailable("response_too_large")
                                        body.extend(block)
                                result = Document(response.status_code, bytes(body), dict(response.headers), str(response.url))
                        if result.status in {403, 429}:
                            seconds = retry_seconds(result.headers) if result.status == 429 else 1800
                            await self._cooldown(host, seconds, "rate_limited" if result.status == 429 else "access_denied")
                            raise Unavailable("rate_limited" if result.status == 429 else "access_denied", time.time() + seconds)
                        if result.status >= 500:
                            raise httpx.ReadError("Upstream temporarily unavailable")
                        self.failures[host] = 0
                        break
                    except (httpx.TransportError, TimeoutError, OSError) as exc:
                        if attempt == 0 and method in {"GET", "HEAD"}:
                            await asyncio.sleep(0.25 + random.random() * 0.2)
                            continue
                        self.failures[host] += 1
                        if self.failures[host] >= 2:
                            await self._cooldown(host, 90, "temporarily_unavailable")
                        raise Unavailable("temporarily_unavailable") from exc
                    except UnsafeAddress as exc:
                        raise Unavailable("unsafe_address") from exc
                    finally:
                        self.next_at[host] = time.monotonic() + 0.15
                if result is None:
                    raise Unavailable("temporarily_unavailable")
            if result.status in {301, 302, 303, 307, 308}:
                # Never replay a POST or forward a Telegraph token to a redirect.
                if method == "POST" or hop == redirects:
                    raise Unavailable("redirect_limit")
                location = result.headers.get("location")
                if not location:
                    raise Unavailable("invalid_redirect")
                url = urljoin(result.url, location)
                continue
            return result
        raise Unavailable("redirect_limit")

    async def json(self, url, **kwargs):
        doc = await self.request(url, **kwargs)
        if not 200 <= doc.status < 300:
            raise Unavailable("source_unavailable")
        try:
            return doc.json()
        except (ValueError, UnicodeError):
            raise Unavailable("invalid_response") from None
