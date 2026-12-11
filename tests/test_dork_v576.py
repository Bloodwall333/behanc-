"""Offline safety and compatibility checks for optional SearXNG V5.7.6."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import types
import unittest
from unittest.mock import patch, AsyncMock

import httpx
from bot.public_search_v572 import SearchHit
from bot.dork_searxng_v576 import OptionalSearxEngine, state_for_error, http_error_code, retry_after_seconds
from bot.dork_runtime_v576 import ResearchDesk576, install


def response_error(code, headers=None):
    req = httpx.Request('GET', 'https://public.example.org/search')
    resp = httpx.Response(code, request=req, headers=headers or {})
    return httpx.HTTPStatusError('Denied', request=req, response=resp)


def make_engine(web=None, url='https://searx.example.org'):
    with patch.dict(os.environ, {'SEARXNG_URL':url}):
        return OptionalSearxEngine(web or object())


class Classifier(unittest.TestCase):
    def test_status_403(self):
        self.assertEqual(state_for_error(response_error(403)), ('Forbidden','HTTP 403',1800))
    def test_status_429(self):
        self.assertEqual(state_for_error(response_error(429)), ('Rate limited','HTTP 429',900))
    def test_retry_after(self):
        self.assertEqual(retry_after_seconds(response_error(429,{'Retry-After':'1800'})),1800)
        self.assertEqual(state_for_error(response_error(429,{'Retry-After':'1800'}))[2],1800)
    def test_server_errors(self):
        self.assertEqual(state_for_error(response_error(503))[1],'HTTP 503')
    def test_timeout(self):
        self.assertEqual(state_for_error(asyncio.TimeoutError())[1],'Timeout')
    def test_bad_json(self):
        self.assertEqual(state_for_error(ValueError('bad payload'))[1],'Invalid response')
    def test_never_expose_raw_exception_text(self):
        raw='SECRET-KEY-NEVER-PRINT'
        self.assertNotIn(raw, ' '.join(map(str,state_for_error(ValueError(raw)))))
    def test_invalid_code(self):
        self.assertIsNone(http_error_code(RuntimeError('403')))


class Engine(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine=make_engine()
        self.engine.plan=lambda q,m,d:(('searxng',q),('wikipedia',q))
        self.backend=self.engine._provider
        async def fake_provider(provider,query):
            if provider=='searxng':
                return await self.backend(provider,query)
            return [SearchHit('Other index hit','https://example.com/other','Other provider was successful','Wikipedia')]
        self.engine._provider=fake_provider

    async def test_healthy_results_consolidated(self):
        self.engine._json=AsyncMock(return_value={'results':[
            {'title':'Searx Result','url':'https://example.net/ok','content':'valid research'}]})
        bundle=await self.engine.research('relevant','web')
        self.assertEqual(len(bundle.hits),2)
        self.assertIn('SearXNG',{hit.provider for hit in bundle.hits})
        self.assertIn('Online',self.engine.health_summary())
        self.assertNotIn('SearXNG',str(bundle.failed))

    async def test_zero_results_valid_response(self):
        self.engine._json=AsyncMock(return_value={'results':[]})
        bundle=await self.engine.research('topic','web')
        self.assertEqual(len(bundle.hits),1)
        self.assertIn('Online',self.engine.health_summary())

    async def test_429_fallback_and_cooldown(self):
        self.engine._json=AsyncMock(side_effect=response_error(429))
        bundle=await self.engine.research('topic','web')
        self.assertEqual(len(bundle.hits),1)
        self.assertIn('429',bundle.failed[0])
        self.assertIn('429',self.engine.health_summary())
        await self.engine.research('topic','web')
        self.assertEqual(self.engine._json.await_count,1)
        self.assertIn('next check',self.engine.health_summary())

    async def test_403_fallback(self):
        self.engine._json=AsyncMock(side_effect=response_error(403))
        bundle=await self.engine.research('topic','web')
        self.assertIn('403',bundle.failed[0])
        self.assertEqual(len(bundle.hits),1)

    async def test_timeout_fallback(self):
        self.engine._json=AsyncMock(side_effect=asyncio.TimeoutError())
        bundle=await self.engine.research('topic','web')
        self.assertEqual(len(bundle.hits),1)
        self.assertIn('Timeout',bundle.failed[0])

    async def test_invalid_json_fallback(self):
        self.engine._json=AsyncMock(return_value={'blocked':'html'})
        bundle=await self.engine.research('topic','web')
        self.assertEqual(len(bundle.hits),1)
        self.assertIn('Invalid response',bundle.failed[0])

    async def test_recovery_after_cooldown(self):
        self.engine._json=AsyncMock(side_effect=[response_error(429),{'results':[
            {'title':'Recovered','url':'https://example.net/good','content':'fine'}]}])
        first=await self.engine.research('topic','web')
        self.assertEqual(len(first.hits),1)
        self.engine._searx_next=time.monotonic()-1
        second=await self.engine.research('topic','web')
        self.assertEqual(len(second.hits),2)
        self.assertIn('Online',self.engine.health_summary())

    async def test_query_url_is_encoded(self):
        self.engine._json=AsyncMock(return_value={'results':[]})
        await self.engine.research('hello world & test','web')
        first=self.engine._json.await_args.args[0]
        self.assertIn('q=hello+world+%26+test',first)
        self.assertIn('format=json',first)
        self.assertEqual(first.count('/search?'),1)

    async def test_disabled_makes_no_requests(self):
        engine=make_engine(url='')
        engine._json=AsyncMock()
        self.assertNotIn('searxng',[k for k,q in engine.plan('topic','web','deep')])
        self.assertIn('Disabled',engine.health_summary())
        engine._json.assert_not_awaited()

    async def test_real_engine_plan_unchanged(self):
        e=make_engine()
        self.assertIn('searxng',[k for k,q in e.plan('topic','web','standard')])
        self.assertNotIn('searxng',[k for k,q in e.plan('topic','news','standard')])
        self.assertNotIn('searxng',[k for k,q in e.plan('topic','web','quick')])

    async def test_overlapping_requests_are_serialized(self):
        self.engine._json=AsyncMock(return_value={'results':[]})
        out=await asyncio.gather(self.engine.research('one','web'),self.engine.research('two','web'))
        self.assertEqual([len(b.hits) for b in out],[1,1])
        self.assertEqual(self.engine._json.await_count,1)

    async def test_preserves_other_failures(self):
        async def call(p,q):
            if p=='searxng':return await self.backend(p,q)
            raise RuntimeError('offline')
        self.engine._provider=call
        self.engine._json=AsyncMock(side_effect=response_error(403))
        bundle=await self.engine.research('topic','web')
        self.assertIn('SearXNG',bundle.failed[0])
        self.assertIn('wikipedia',bundle.failed)


class FakeCommandHandler:
    def __init__(self,name,callback):
        self.commands=frozenset(name if isinstance(name,tuple) else [name])
        self.callback=callback

class FakeCallbackHandler:
    def __init__(self,callback,pattern):
        self.callback=callback
        self.pattern=pattern

class FakeApp:
    def __init__(self,ambiguous=False):
        self.handlers={0:[FakeCommandHandler(name,object()) for name in
                           ('start','dork','screen','dorkhelp','dorksources',
                            'dorkstatus','dorkoperators','dorkcover')]}
        self.handlers[0].append(FakeCallbackHandler(object(),r'^d573:[a-f0-9]{10}:[0-9]{1,2}$'))
        if ambiguous:
            self.handlers[0].append(FakeCommandHandler('dork',object()))

class Installation(unittest.TestCase):
    def setUp(self):
        import bot
        self.patched=types.ModuleType('bot.handlers')
        self.patched.protected=lambda fn:fn
        self.patched.COMMON=[('start','Start')]
        self.patched.ADMIN=[]
        self.module=types.ModuleType('telegram.ext')
        self.module.CommandHandler=FakeCommandHandler
        self.module.CallbackQueryHandler=FakeCallbackHandler
        self.scope=patch.dict(sys.modules,{'telegram.ext':self.module,'bot.handlers':self.patched})
        self.scope.start()
        self.bot=patch.object(bot,'handlers',self.patched,create=True)
        self.bot.start()
    def tearDown(self):
        self.bot.stop()
        self.scope.stop()
    def test_other_commands_untouched(self):
        app=FakeApp()
        before=[app.handlers[0][i] for i in (0,2,7)]
        desk=install(app,types.SimpleNamespace(s=types.SimpleNamespace(web=object())))
        self.assertIsInstance(desk,ResearchDesk576)
        self.assertEqual(before,[app.handlers[0][i] for i in (0,2,7)])
        self.assertEqual(len(app.handlers[0]),9)
    def test_no_duplicate_handlers(self):
        app=FakeApp()
        handlers=types.SimpleNamespace(s=types.SimpleNamespace(web=object()))
        install(app,handlers)
        install(app,handlers)
        for name in ('dork','dorkhelp','dorksources','dorkstatus','dorkoperators'):
            self.assertEqual(sum(isinstance(h,FakeCommandHandler) and name in h.commands
                                 for h in app.handlers[0]),1)
    def test_ambiguous_unchanged(self):
        app=FakeApp(True)
        before=list(app.handlers[0])
        with self.assertRaisesRegex(RuntimeError,'Duplicate'):
            install(app,types.SimpleNamespace(s=types.SimpleNamespace(web=object())))
        self.assertEqual(app.handlers[0],before)
    def test_missing_callback_unchanged(self):
        app=FakeApp()
        app.handlers[0].pop()
        before=list(app.handlers[0])
        with self.assertRaisesRegex(RuntimeError,'Expected'):
            install(app,types.SimpleNamespace(s=types.SimpleNamespace(web=object())))
        self.assertEqual(app.handlers[0],before)


if __name__=='__main__':
    unittest.main(verbosity=1)
