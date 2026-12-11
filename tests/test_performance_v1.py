"""Dependency-light offline regression tests. Execute as a file, not as tests.X."""
import asyncio
from contextlib import redirect_stderr
import io
import unittest
from unittest.mock import Mock

import httpx
from bot.web import Web, SourceUnavailable
from bot.errors import ErrorIndex


class WebTests(unittest.IsolatedAsyncioTestCase):
    async def test_503_retries_get_and_recovers(self):
        statuses = [503, 503, 200]
        calls = []
        def response(request):
            calls.append(request.method)
            code = statuses.pop(0)
            return httpx.Response(code, content=b'ok')
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            with unittest.mock.patch('bot.web.asyncio.sleep', new_callable=unittest.mock.AsyncMock):
                body, _, status = await Web(client, resolve_hosts=False).bytes('https://example.org/a')
        self.assertEqual((body, status, calls), (b'ok', 200, ['GET']*3))

    async def test_retry_budget_stops_after_three(self):
        count = [0]
        def response(request):
            count[0] += 1
            return httpx.Response(503)
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            with unittest.mock.patch('bot.web.asyncio.sleep', new_callable=unittest.mock.AsyncMock):
                with self.assertRaises(httpx.HTTPStatusError):
                    await Web(client, resolve_hosts=False).bytes('https://example.org/a')
        self.assertEqual(count[0], 3)

    async def test_429_long_retry_after_is_not_retried(self):
        count = [0]
        def response(request):
            count[0] += 1
            return httpx.Response(429, headers={'retry-after': '120'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            with self.assertRaises(httpx.HTTPStatusError):
                await Web(client, resolve_hosts=False).bytes('https://example.org/a')
        self.assertEqual(count[0], 1)

    async def test_429_retry_after_is_bounded(self):
        from bot.web import _retry_delay
        request = httpx.Request('GET', 'https://example.org/a')
        response = httpx.Response(429, headers={'retry-after': '120'}, request=request)
        error = httpx.HTTPStatusError('rate limited', request=request, response=response)
        self.assertEqual(_retry_delay(error, 1), 3.0)

    async def test_403_not_retried(self):
        count = [0]
        def response(request):
            count[0] += 1
            return httpx.Response(403)
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            with self.assertRaises(httpx.HTTPStatusError):
                await Web(client, resolve_hosts=False).bytes('https://example.org/a')
        self.assertEqual(count[0], 1)

    async def test_post_never_retried(self):
        count = [0]
        def response(request):
            count[0] += 1
            return httpx.Response(503)
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            with self.assertRaises(httpx.HTTPStatusError):
                await Web(client, resolve_hosts=False).bytes('https://example.org/a', method='POST', data={'x':1})
        self.assertEqual(count[0], 1)

    async def test_network_get_recovers(self):
        count = [0]
        def response(request):
            count[0] += 1
            if count[0] == 1:
                raise httpx.ReadTimeout('connection stalled')
            return httpx.Response(200, content=b'ok')
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            with unittest.mock.patch('bot.web.asyncio.sleep', new_callable=unittest.mock.AsyncMock):
                body, _, status = await Web(client, resolve_hosts=False).bytes('https://example.org/a')
        self.assertEqual((body,status,count[0]),(b'ok',200,2))

    async def test_nonpublic_redirect_not_retried(self):
        count = [0]
        def response(request):
            count[0] += 1
            return httpx.Response(302, headers={'location': 'https://127.0.0.1/admin'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            with self.assertRaises(SourceUnavailable):
                await Web(client, resolve_hosts=False).bytes('https://example.org/a')
        self.assertEqual(count[0], 1)

    async def test_repeated_public_dns_check_uses_short_cache(self):
        lookup = Mock(return_value=[(2, 1, 6, '', ('1.1.1.1', 443))])
        web = Web(resolve_hosts=True)
        with unittest.mock.patch('bot.web.socket.getaddrinfo', lookup):
            await web.validate('https://example.org/a')
            await web.validate('https://example.org/b')
        self.assertEqual(lookup.call_count, 1)

    async def test_disallowed_ip_never_cached(self):
        lookup = Mock(return_value=[(2, 1, 6, '', ('127.0.0.1', 443))])
        web = Web(resolve_hosts=True)
        with unittest.mock.patch('bot.web.socket.getaddrinfo', lookup):
            for _ in range(2):
                with self.assertRaises(SourceUnavailable):
                    await web.validate('https://example.org/a')
        self.assertEqual(lookup.call_count, 2)

    async def test_download_failure_removes_partial_file(self):
        from pathlib import Path
        import tempfile
        def response(request):
            return httpx.Response(200, content=b'123456789')
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/'item.tmp'
            async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
                with self.assertRaises(SourceUnavailable):
                    await Web(client, resolve_hosts=False).download('https://example.org/a', target, limit=3)
                self.assertFalse(target.exists())


class ErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_errors_are_persisted_even_if_log_suppressed(self):
        db = Mock()
        db.error = unittest.mock.AsyncMock()
        service = ErrorIndex(db)
        service.logger = Mock()
        first = await service.record('test', RuntimeError('duplicate'))
        second = await service.record('test', RuntimeError('duplicate'))
        self.assertEqual(first, second)
        self.assertEqual(db.error.await_count, 2)
        self.assertEqual(service.logger.warning.call_count, 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
