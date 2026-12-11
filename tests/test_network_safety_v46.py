import asyncio
import ipaddress
import socket
import sys

import httpx
import pytest

from bot.network_safety import (PublicNetworkBackend, UnsafeAddress, child_environment,
                               public_address, public_https_url, public_client, PublicHTTPTransport)
from bot.web import Web, SourceUnavailable


@pytest.mark.parametrize('address', ['127.0.0.1','10.0.0.1','192.168.1.1','169.254.169.254',
    '100.64.0.1','0.0.0.0','224.0.0.1','::1','fc00::1','fe80::1','ff02::1',
    '::ffff:127.0.0.1','64:ff9b::7f00:1','2002:7f00:1::1'])
def test_private_metadata_multicast_and_transition_addresses_rejected(address):
    assert not public_address(address)


@pytest.mark.parametrize('url', ['https://localhost./x','https://user@example.org/a',
    'https://example.org:8080/a','http://example.org/a','file:///etc/passwd',
    'https://[::ffff:127.0.0.1]/x','https://example.org/\r\nX: 1'])
def test_unsafe_https_url_forms_rejected(url):
    assert not public_https_url(url)


@pytest.mark.asyncio
async def test_dns_rebinding_is_blocked_at_connect_even_after_public_preflight():
    connections = []
    class Backend:
        async def connect_tcp(self, *args, **kwargs):
            connections.append(args)
    async def resolve(host, port):
        return ['127.0.0.1']  # The second DNS answer differs from preflight.
    transport = PublicNetworkBackend(Backend(), resolve)
    with pytest.raises(UnsafeAddress):
        await transport.connect_tcp('attacker.example.org', 443)
    assert not connections


@pytest.mark.asyncio
async def test_validated_numeric_ip_is_used_without_second_dns_resolution():
    connections = []
    marker = object()
    class Backend:
        async def connect_tcp(self, host, port, timeout, **kwargs):
            connections.append((host, port))
            return marker
    async def resolve(host, port):
        assert host == 'example.org'
        return ['1.1.1.1']
    backend = PublicNetworkBackend(Backend(), resolve)
    assert await backend.connect_tcp('example.org', 443) is marker
    assert connections == [('1.1.1.1', 443)]


@pytest.mark.asyncio
async def test_mixed_public_private_dns_answers_are_rejected():
    async def resolve(host, port): return ['1.1.1.1', '192.168.0.1']
    with pytest.raises(UnsafeAddress):
        await PublicNetworkBackend(resolver=resolve).connect_tcp('mixed.example.org', 443)


@pytest.mark.asyncio
async def test_redirect_cannot_leak_post_body_or_api_key_to_another_host():
    requests = []
    def response(request):
        requests.append(request)
        return httpx.Response(307, headers={'location':'https://other.example.org/endpoint'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        web = Web(client, resolve_hosts=False)
        with pytest.raises(SourceUnavailable, match='private request body'):
            await web.bytes('https://example.org/source', method='POST',
                            data={'secret':'value'}, headers={'X-API-Key':'value'})
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_compressed_response_cannot_expand_past_memory_budget():
    import gzip
    def response(request):
        return httpx.Response(200, headers={'content-encoding':'gzip'}, content=gzip.compress(b'a'*100000))
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        with pytest.raises(SourceUnavailable, match='transfer limit'):
            await Web(client, resolve_hosts=False).bytes('https://example.org/a', limit=100)


def test_children_do_not_inherit_credentials_or_proxy_settings(monkeypatch):
    for key in ('BOT_TOKEN','VOICE_SESSION_STRING','VOICE_API_HASH','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY'):
        monkeypatch.setenv(key, 'secret-or-untrusted-proxy')
    env = child_environment()
    assert not any(key in env for key in ('BOT_TOKEN','VOICE_SESSION_STRING','VOICE_API_HASH','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY'))
    assert env['OMP_NUM_THREADS'] == '2'


@pytest.mark.asyncio
async def test_public_http_client_uses_tls_and_ignores_environment_proxies(monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1')
    async with public_client() as client:
        assert not client._trust_env
        assert isinstance(client._transport._pool._network_backend, PublicNetworkBackend)
        assert client._transport._pool._ssl_context.check_hostname


@pytest.mark.asyncio
async def test_real_httpcore_path_preserves_hostname_for_tls_and_host_header():
    # Real httpx/httpcore processing, with only the socket replaced. No network.
    connections, sni, sent = [], [], []
    class Stream:
        def __init__(self): self.used = False
        async def write(self, buffer, timeout=None): sent.append(bytes(buffer))
        async def read(self, max_bytes, timeout=None):
            if self.used: return b''
            self.used = True
            return b'HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n<rss/>'
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            assert ssl_context.check_hostname
            sni.append(server_hostname)
            return self
        async def aclose(self): pass
        def get_extra_info(self, info): return False if info == 'is_readable' else None
    class Backend:
        async def connect_tcp(self, host, port, timeout=None, **kwargs):
            connections.append((host,port))
            return Stream()
    async def resolve(host, port): return ['1.1.1.1']
    transport = PublicHTTPTransport()
    transport._pool._network_backend = PublicNetworkBackend(Backend(), resolve)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        body, _, status = await Web(client, resolve_hosts=False).bytes('https://example.org/feed')
    assert body == b'<rss/>' and status == 200
    assert connections == [('1.1.1.1',443)]
    assert sni == ['example.org']
    assert b'Host: example.org' in b''.join(sent)
