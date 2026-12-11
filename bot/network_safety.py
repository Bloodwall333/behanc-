"""Public HTTPS transport with DNS checked at the actual TCP connection.

TLS still uses the original hostname. The TCP backend connects to the validated
numeric address, so a second DNS lookup cannot redirect it to a private network.
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from urllib.parse import urlsplit

import httpcore
import httpx
from httpcore._backends.auto import AutoBackend


class UnsafeAddress(ValueError):
    pass


def public_address(value):
    try:
        address = ipaddress.ip_address(value)
        if getattr(address, 'ipv4_mapped', None):
            address = address.ipv4_mapped
        # IPv6 transition mechanisms can embed another network destination.
        if address.version == 6 and (address.sixtofour or address.teredo or
                address in ipaddress.ip_network('64:ff9b::/96') or
                address in ipaddress.ip_network('64:ff9b:1::/48')):
            return False
        return address.is_global and not (address.is_multicast or address.is_reserved
            or address.is_loopback or address.is_link_local or address.is_unspecified)
    except (ValueError, TypeError):
        return False


def public_https_url(url):
    try:
        if not isinstance(url, str) or len(url) > 4096 or any(ord(c) < 33 for c in url):
            return False
        parsed = urlsplit(url)
        host = (parsed.hostname or '').rstrip('.').lower()
        if (parsed.scheme != 'https' or not host or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443)
                or '%' in host or '\\' in url or host in ('localhost', 'localhost.localdomain')
                or host.endswith(('.localhost', '.local', '.internal', '.test', '.invalid'))):
            return False
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return True
        return public_address(host)
    except (ValueError, UnicodeError):
        return False


class PublicNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, backend=None, resolver=None):
        self.backend = backend or AutoBackend()
        self.resolver = resolver

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        host = host.decode('ascii') if isinstance(host, bytes) else host
        if port != 443:
            raise UnsafeAddress('Only public HTTPS connections are permitted.')
        try:
            ipaddress.ip_address(host)
            addresses = [host]
        except ValueError:
            async def resolve():
                if self.resolver:
                    return await self.resolver(host, port)
                records = await asyncio.get_running_loop().getaddrinfo(
                    host, port, type=socket.SOCK_STREAM)
                return [record[4][0] for record in records]
            addresses = await asyncio.wait_for(resolve(), min(timeout or 12, 12))
        if not addresses or any(not public_address(address) for address in addresses):
            raise UnsafeAddress('DNS returned a non-public network address.')
        last = None
        async with asyncio.timeout(timeout or 12):
            for address in dict.fromkeys(addresses):
                try:
                    return await self.backend.connect_tcp(address, port, timeout,
                        local_address=local_address, socket_options=socket_options)
                except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                    last = exc
        raise last or httpcore.ConnectError('No public endpoint could be reached.')

    async def connect_unix_socket(self, *args, **kwargs):
        raise UnsafeAddress('Unix sockets are not permitted for public downloads.')

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


class PublicHTTPTransport(httpx.AsyncHTTPTransport):
    def __init__(self):
        # httpcore's network_backend is the connection-level extension point.
        # The inherited httpx transport handles its documented response adapter.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            max_connections=12, max_keepalive_connections=8, keepalive_expiry=20,
            retries=0, network_backend=PublicNetworkBackend())


def public_client(*, allow_compressed=False, **kwargs):
    # Public media transfers remain strict identity-only. Small RSS/API reads
    # may opt into compression because Web._read_inner counts decoded bytes.
    async def check_response(response):
        encoding = response.headers.get('content-encoding', 'identity').lower()
        if not allow_compressed and encoding not in ('identity', ''):
            raise UnsafeAddress('Compressed source responses are rejected to enforce memory limits.')
        if allow_compressed and encoding not in ('identity', '', 'gzip', 'deflate', 'br'):
            raise UnsafeAddress('Unsupported compressed source encoding.')
    headers = dict(kwargs.pop('headers', {}))
    headers['Accept-Encoding'] = 'gzip, deflate' if allow_compressed else 'identity'
    kwargs['headers'] = headers
    hooks = dict(kwargs.pop('event_hooks', {}))
    hooks['response'] = [check_response, *hooks.get('response', [])]
    kwargs['event_hooks'] = hooks
    kwargs.update(transport=PublicHTTPTransport(), trust_env=False, follow_redirects=False)
    return httpx.AsyncClient(**kwargs)


def child_environment():
    """Pass runtime paths to children, without bot credentials or implicit proxies."""
    keys = ('PATH', 'HOME', 'TMPDIR', 'TEMP', 'LANG', 'LC_ALL', 'LD_LIBRARY_PATH',
            'SSL_CERT_FILE', 'SSL_CERT_DIR', 'SYSTEMROOT', 'PYTHONPATH', 'MG37_AUDIO_BRIDGE', 'SCREEN_LIBRARY_DIR')
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(PYTHONUNBUFFERED='1', PYTHONFAULTHANDLER='1',
               OMP_NUM_THREADS='2', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')
    return env


def install_download_guard():
    """Guard yt-dlp's Python sockets. External network downloaders are disabled.

    This is application-level protection, not an OS sandbox. Only install in
    dedicated downloader children; MTProto uses its own Telegram endpoints.
    """
    original_resolve = socket.getaddrinfo
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def resolve(host, port, *args, **kwargs):
        records = original_resolve(host, port, *args, **kwargs)
        if not records or any(not public_address(record[4][0]) for record in records):
            raise UnsafeAddress('Downloader DNS returned a non-public address.')
        return records

    def check(address):
        if not isinstance(address, tuple) or len(address) < 2:
            raise UnsafeAddress('Only Internet sockets are allowed for downloads.')
        host, port = address[:2]
        if port != 443 or not public_address(host):
            raise UnsafeAddress('Downloader connections must use public HTTPS endpoints.')

    def connect(sock, address):
        check(address)
        return original_connect(sock, address)

    def connect_ex(sock, address):
        check(address)
        return original_connect_ex(sock, address)

    socket.getaddrinfo = resolve
    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
