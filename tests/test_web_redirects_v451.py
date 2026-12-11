"""Deterministic redirect tests (no internet and no Telegram credentials)."""
import asyncio
import httpx
import pytest
from bot.web import Web, SourceUnavailable


def run(coro):
    return asyncio.run(coro)


def test_ten_public_https_redirects_permitted():
    # r0 -> ... r10 is 10 redirects.
    def adjusted(request):
        n = int(request.url.path[2:])
        if n == 10:
            return httpx.Response(200, content=b'<rss />')
        return httpx.Response(302, headers={'location': f'/r{n+1}'})
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(adjusted)) as client:
            return await Web(client, resolve_hosts=False).bytes('https://example.org/r0')
    body, _, status = run(scenario())
    assert body == b'<rss />' and status == 200


def test_redirect_loop_detected():
    def handler(request):
        if request.url.path == '/a':
            return httpx.Response(301, headers={'location': '/b'})
        return httpx.Response(301, headers={'location': '/a'})
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await Web(client, resolve_hosts=False).bytes('https://example.org/a')
    with pytest.raises(SourceUnavailable, match='loop'):
        run(scenario())


def test_private_destination_remains_blocked():
    def handler(request):
        return httpx.Response(302, headers={'location': 'https://127.0.0.1/admin'})
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await Web(client, resolve_hosts=False).bytes('https://example.org/a')
    with pytest.raises(SourceUnavailable, match='non-public'):
        run(scenario())


def test_redirect_limit_enforced():
    def handler(request):
        n = int(request.url.path[2:])
        return httpx.Response(302, headers={'location': f'/r{n+1}'})
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await Web(client, resolve_hosts=False).bytes('https://example.org/r0')
    with pytest.raises(SourceUnavailable, match='10 HTTPS'):
        run(scenario())
