"""Offline V5.7.5 QA. No Telegram, DNS, Internet, or API credentials required."""
from __future__ import annotations

import asyncio
import os
import sys
import types
import unittest
from unittest.mock import patch, AsyncMock

from bot.dork_sources_v575 import (
  KeylessResearchEngine, parse_github, parse_openalex, parse_openlibrary,
  parse_stackexchange, parse_arxiv, parse_searxng, extract_public_snippet,
  configured_searxng, old, friendly_suggestion,
)
from bot.public_search_v572 import SearchHit
from bot.dork_runtime_v575 import HELP, SOURCES, OPERATORS, ResearchDesk575, install


class Parsing(unittest.TestCase):
    def test_github(self):
        rows=parse_github({'items':[{'full_name':'a/project','html_url':'https://github.com/a/project',
                                      'stargazers_count':34,'description':'Useful'}]})
        self.assertEqual(len(rows),1)
        self.assertIn('34 stars',rows[0].description)
    def test_github_malicious_url(self):
        self.assertEqual(parse_github({'items':[{'full_name':'bad','html_url':'http://127.0.0.1/'}]}),[])
    def test_openalex(self):
        rows=parse_openalex({'results':[{'display_name':'Paper','doi':'https://doi.org/10.123/abc',
                                        'publication_year':2025}]})
        self.assertEqual(rows[0].provider,'OpenAlex')
    def test_openlibrary(self):
        rows=parse_openlibrary({'docs':[{'key':'/works/OL123W','title':'Book'},
                                         {'key':'/works/../bad','title':'Private'}]})
        self.assertEqual(len(rows),1)
    def test_stackexchange(self):
        self.assertEqual(parse_stackexchange({'items':[{'title':'hello','link':'https://stackoverflow.com/questions/1',
                                                       'answer_count':3}]} )[0].provider,'Stack Overflow')
    def test_arxiv(self):
        xml=b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://arxiv.org/abs/1234.5678</id><title>Research</title><summary>Full paper</summary></entry></feed>'
        self.assertEqual(parse_arxiv(xml)[0].title,'Research')
    def test_searxng(self):
        rows=parse_searxng({'results':[{'title':'A','url':'https://example.org/a','content':'B'}]})
        self.assertEqual(rows[0].provider,'SearXNG')
    def test_snippet(self):
        data=b'<html><head><meta name="description" content="An excellent detail"></head><body><p>Short</p></body></html>'
        self.assertIn('excellent',extract_public_snippet(data))
    def test_snippet_ignores_binary(self):
        self.assertEqual(extract_public_snippet(b'\x00\xff\x01\x00'), '')
    def test_parser_modes(self):
        self.assertEqual(old.parse_request(['deep','code','python','telegram']),('python telegram','code','deep'))
        self.assertEqual(old.parse_request(['datasets','climate']),('climate','datasets','standard'))
    def test_reject_searx_internal(self):
        for url in ['http://localhost','https://127.0.0.1','https://example.org/path',
                    'https://user:pass@example.org','https://example.org?secret=1']:
            with self.subTest(url=url),patch.dict(os.environ,{'SEARXNG_URL':url}):
                self.assertIsNone(configured_searxng())
    def test_valid_searx(self):
        with patch.dict(os.environ,{'SEARXNG_URL':'https://research.example.net'}):
            self.assertEqual(configured_searxng(),'https://research.example.net')
    def test_menu_removes_paid_providers(self):
        self.assertNotIn('Google Custom Search',SOURCES)
        self.assertNotIn('Brave Search',SOURCES)
        self.assertIn('Telegraph',HELP)
        self.assertIn('filetype:pdf',OPERATORS)
    def test_refinement(self):
        self.assertIn('scientific',friendly_suggestion('RNA','scholar'))


class Engine(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine=KeylessResearchEngine(object())
    async def test_no_api_providers_even_when_env_keys_exist(self):
        with patch.dict(os.environ,{'BRAVE_SEARCH_API_KEY':'test','GOOGLE_CSE_API_KEY':'test',
                                    'GOOGLE_CSE_CX':'test'}):
            for mode in ['web','docs','news','scholar','archives','reports','profiles','all','code','datasets','books']:
                plan=self.engine.plan('sample',mode,'deep')
                self.assertNotIn('brave',[p for p,_ in plan])
                self.assertNotIn('google_cse',[p for p,_ in plan])
    async def test_api_providers_explicitly_rejected(self):
        with self.assertRaises(ValueError):
            await self.engine._provider('brave','sample')
        with self.assertRaises(ValueError):
            await self.engine._provider('google_cse','sample')
    async def test_plan_keyless_new_sources(self):
        self.assertIn('github',[p for p,_ in self.engine.plan('programming','code','standard')])
        self.assertIn('openalex',[p for p,_ in self.engine.plan('physics','scholar','standard')])
        self.assertIn('openlibrary',[p for p,_ in self.engine.plan('medieval','books','standard')])
        self.assertLessEqual(len(self.engine.plan('topic','all','deep')),14)
    async def test_github_search_interval(self):
        self.engine._json=AsyncMock(return_value={'items':[]})
        await self.engine._provider('github','topic')
        await self.engine._provider('github','topic')
        self.assertEqual(self.engine._json.await_count,1)
    async def test_research_partial_failure(self):
        async def fake_provider(name,query):
            if name=='google':
                raise TimeoutError()
            return [SearchHit('Strong match','https://example.com/data','A useful summary',name)]
        self.engine._provider=fake_provider
        bundle=await self.engine.research('strong match','web','quick')
        self.assertEqual(len(bundle.hits),1)
        self.assertIn('google',bundle.failed)
    async def test_deep_snippet_is_optional(self):
        row=SearchHit('Record','https://example.com/report','', 'Bing index')
        self.engine._provider=AsyncMock(return_value=[row])
        self.engine.web=types.SimpleNamespace(bytes=AsyncMock(return_value=(
          b'<html><head><meta name="description" content="A longer useful research description about a specific publicly available document"></head><body></body></html>',
          {'content-type':'text/html'},200)))
        bundle=await self.engine.research('report','web','deep')
        self.assertIn('longer useful',bundle.hits[0].description)
    async def test_deep_never_reads_unsafe_url(self):
        row=SearchHit('Private','http://127.0.0.1/private','', 'Bing index')
        self.engine._provider=AsyncMock(return_value=[row])
        fake=AsyncMock()
        self.engine.web=types.SimpleNamespace(bytes=fake)
        bundle=await self.engine.research('something','web','deep')
        fake.assert_not_awaited()
        self.assertEqual(bundle.hits,())
    async def test_standard_does_not_enrich(self):
        row=SearchHit('Public','https://example.com','', 'Bing index')
        self.engine._provider=AsyncMock(return_value=[row])
        self.engine.web=types.SimpleNamespace(bytes=AsyncMock())
        await self.engine.research('sample','web','standard')
        self.engine.web.bytes.assert_not_awaited()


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
                          ('start','dork','screen','dorkhelp','dorksources','dorkstatus','dorkcover')]}
        self.handlers[0].append(FakeCallbackHandler(object(),r'^d573:[a-f0-9]{10}:[0-9]{1,2}$'))
        if ambiguous:
            self.handlers[0].append(FakeCommandHandler('dork',object()))

class FakeHandlers:
    def __init__(self):
        self.s=types.SimpleNamespace(web=object())


class Installation(unittest.TestCase):
    def setUp(self):
        import bot
        from bot import command_directory
        self.original_catalog=command_directory.CATALOG
        self.patched=types.ModuleType('bot.handlers')
        self.patched.protected=lambda fn:fn
        self.patched.COMMON=[('start','Start')]
        self.patched.ADMIN=[('dorkcover','Cover')]
        self.module=types.ModuleType('telegram.ext')
        self.module.CommandHandler=FakeCommandHandler
        self.module.CallbackQueryHandler=FakeCallbackHandler
        self.scope=patch.dict(sys.modules,{'telegram.ext':self.module,'bot.handlers':self.patched})
        self.scope.start()
        self.bot=patch.object(bot,'handlers',self.patched,create=True)
        self.bot.start()
    def tearDown(self):
        from bot import command_directory
        command_directory.CATALOG=self.original_catalog
        self.bot.stop()
        self.scope.stop()
    def test_untouched_other_commands(self):
        app=FakeApp()
        before_screen=app.handlers[0][2]
        before_start=app.handlers[0][0]
        desk=install(app,FakeHandlers())
        self.assertIs(app.handlers[0][2],before_screen)
        self.assertIs(app.handlers[0][0],before_start)
        self.assertIsInstance(desk,ResearchDesk575)
        self.assertEqual(len([h for h in app.handlers[0] if isinstance(h,FakeCallbackHandler)]),1)
        self.assertEqual(len([h for h in app.handlers[0] if isinstance(h,FakeCommandHandler) and 'dork' in h.commands]),1)
    def test_no_duplicate_help_entries(self):
        from bot import command_directory
        app=FakeApp()
        install(app,FakeHandlers())
        names=[entry.name for _,entries in command_directory.CATALOG for entry in entries]
        self.assertEqual(names.count('dorkoperators'),1)
        self.assertEqual(names.count('dork'),1)
        self.assertIn('dorkoperators',{n for n,_ in self.patched.COMMON})
    def test_ambiguous_fails_closed(self):
        app=FakeApp(ambiguous=True)
        original=list(app.handlers[0])
        with self.assertRaisesRegex(RuntimeError,'Ambiguous'):
            install(app,FakeHandlers())
        self.assertEqual(original,app.handlers[0])


if __name__=='__main__':
    unittest.main(verbosity=1)
