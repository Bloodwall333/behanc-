"""Offline regression suite for MediaGuard Research Desk 5.7.3 (no network)."""
import asyncio
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch

from bot.public_search_v572 import SearchHit
from bot.dork_search_v573 import (
    ResearchBundle, ResearchEngine, parse_request, parse_ddg_html, parse_news_rss,
    parse_crossref, parse_archive, parse_europepmc, parse_wikipedia, parse_brave,
    parse_google_cse, rank, terms, build_telegraph_nodes, MAX_RESULTS,
)
from bot.dork_runtime_v573 import (
    ResearchDesk, render_page, menu_text, register_help_catalogue,
    register_bot_menu, install,
)


def report(hits=None,failed=(),query='fbi archives',mode='web',depth='deep'):
    if hits is None:
        hits=[SearchHit('FBI Records Research', 'https://www.fbi.gov/history',
                        'Public archives, research and records.', 'Bing RSS')]
    return ResearchBundle(query,mode,depth,tuple(hits),('bing',),tuple(failed),1.1,'14 Oct 2026, 21:00 UTC')


class FakeCommandHandler:
    def __init__(self,command,callback):
        self.commands=frozenset([command] if isinstance(command,str) else command)
        self.callback=callback


class FakeCallbackQueryHandler:
    def __init__(self,callback,pattern):
        self.callback=callback
        self.pattern=pattern


class FakeApplication:
    def __init__(self,commands=('help','dork','screen','dorkcover')):
        self.handlers={0:[FakeCommandHandler(name,object()) for name in commands]}
    def add_handler(self,handler):
        self.handlers[0].append(handler)


class FakeHandlers:
    def __init__(self):
        self.s=types.SimpleNamespace(web=object())
    async def is_admin(self,*_):
        return True


def fake_modules():
    t=types.ModuleType('telegram.ext')
    t.CommandHandler=FakeCommandHandler
    t.CallbackQueryHandler=FakeCallbackQueryHandler
    h=types.ModuleType('bot.handlers')
    h.protected=lambda method:method
    h.COMMON=[('start','Start')]
    h.ADMIN=[('panel','Admin')]
    return {'telegram.ext':t,'bot.handlers':h}


class ParseTests(unittest.TestCase):
    def test_modes_and_depth(self):
        self.assertEqual(parse_request(['deep','docs','fbi','archives']),('fbi archives','docs','deep'))
        self.assertEqual(parse_request(['docs','deep','scientific','documents']),('scientific documents','docs','deep'))
        self.assertEqual(parse_request(['fbi','archives']),('fbi archives','web','standard'))
        self.assertEqual(parse_request(['quick','news','latest']),('latest','news','quick'))
    def test_invalid_query(self):
        for args in ([],['deep'],['  '],['a'*181]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                parse_request(args)
    def test_query_terms(self):
        self.assertIn('fbi',terms('The FBI Archives'))
    def test_rank_specificity(self):
        a=SearchHit('FBI archives and records','https://www.fbi.gov/history','records','Bing')
        b=SearchHit('Random recipes','https://example.com/food','','Bing')
        self.assertGreater(rank(a,'fbi archives','web'),rank(b,'fbi archives','web'))
    def test_duckduckgo_tracking_decoding(self):
        html='''<div class="result"><h2><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fpaper">Paper title</a></h2><a class="result__snippet">Excerpt</a></div>'''
        hits=parse_ddg_html(html)
        self.assertEqual(len(hits),1)
        self.assertEqual(hits[0].url,'https://example.org/paper')
    def test_rss_and_xml_safety(self):
        xml=b'<rss><channel><item><title>Title</title><link>https://example.org/paper</link><description>More</description></item></channel></rss>'
        self.assertEqual(len(parse_news_rss(xml,'News')),1)
        dangerous=b'<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss>&xxe;</rss>'
        with self.assertRaises(Exception):
            parse_news_rss(dangerous,'News')
    def test_crossref_parser(self):
        obj={'message':{'items':[{'title':['Test paper'], 'URL':'https://doi.org/10.1111/example','published':{'date-parts':[[2024]]}}]}}
        self.assertEqual(parse_crossref(obj)[0].provider,'Crossref')
    def test_archive_identifier_safety(self):
        obj={'response':{'docs':[{'identifier':'good-record','title':'Good'},
                                 {'identifier':'../bad','title':'Bad'}]}}
        self.assertEqual(len(parse_archive(obj)),1)
    def test_wiki_and_pmc(self):
        self.assertEqual(len(parse_wikipedia({'query':{'search':[{'title':'Records','snippet':'Public'}]}})),1)
        self.assertEqual(parse_europepmc({'resultList':{'result':[{'title':'Study','pmcid':'PMC12345'}]}})[0].url,
                         'https://europepmc.org/articles/PMC12345')
    def test_licensed_sources(self):
        brave={'web':{'results':[{'title':'Valid','url':'https://example.org','description':'D'}]}}
        google={'items':[{'title':'Valid','link':'https://example.org','snippet':'D'}]}
        self.assertEqual(len(parse_brave(brave)),1)
        self.assertEqual(len(parse_google_cse(google)),1)


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_plan_broad_and_deep(self):
        engine=ResearchEngine(object())
        self.assertGreater(len(engine.plan('archives','all','deep')),
                           len(engine.plan('archives','web','quick')))
        self.assertLessEqual(len(engine.plan('archives','all','deep')),13)
    async def test_dedupe_and_partial_provider_error(self):
        engine=ResearchEngine(object())
        async def source(key,text):
            if key=='google':
                raise TimeoutError('blocked')
            if key=='bing':
                return [SearchHit('FBI Records','https://www.fbi.gov/records','Records','Bing')]
            return [SearchHit('FBI Records','https://www.fbi.gov/records#more','Records','DDG')]
        engine._provider=source
        bundle=await engine.research('fbi records','web','quick')
        self.assertEqual(len(bundle.hits),1)
        self.assertIn('google',bundle.failed)
    async def test_no_fake_matches(self):
        engine=ResearchEngine(object())
        engine._provider=AsyncMock(return_value=[])
        bundle=await engine.research('not found','scholar','quick')
        self.assertEqual(bundle.hits,())
    async def test_publish_without_cover(self):
        engine=ResearchEngine(object())
        engine._token=AsyncMock(return_value='token')
        engine._api=AsyncMock(return_value={'url':'https://telegra.ph/Report-01'})
        url=await engine.publish_bundle(report(),cover_url=None)
        self.assertTrue(url.startswith('https://telegra.ph/'))
        self.assertIn('content',engine._api.call_args.args[1])
    async def test_report_nodes_evidence(self):
        nodes=build_telegraph_nodes(report(),None)
        self.assertIn('https://www.fbi.gov/history',str(nodes))
        self.assertFalse(any(node.get('tag')=='figure' for node in nodes))


class PresentationTests(unittest.TestCase):
    def test_detailed_html_and_escape(self):
        bundle=report([SearchHit('<Important> FBI Report', 'https://www.fbi.gov/history',
                                 '<b>Unverified</b> summary','Google')])
        text=render_page(bundle)
        self.assertIn('&lt;Important&gt;',text)
        self.assertNotIn('<Important>',text)
        self.assertIn('Unverified&lt;/b&gt; summary',text)
        self.assertIn('fbi.gov',text)
        self.assertNotIn('MEDIA GUARD | PUBLIC RESEARCH',text)
    def test_pagination_up_to_eighty(self):
        hits=[SearchHit('Title '+str(i),f'https://example.org/{i}', 'Description','Bing') for i in range(80)]
        bundle=report(hits)
        self.assertEqual(len(render_page(bundle,0)),len(render_page(bundle,0)))
        self.assertIn('Page 1/16',render_page(bundle,0))
        self.assertIn('Page 16/16',render_page(bundle,15,'https://telegra.ph/Test-01'))
        self.assertNotIn('79.',render_page(bundle,0))
        with self.assertRaises(ValueError):
            render_page(bundle,16)
        self.assertLess(len(render_page(bundle,15)),3800)
    def test_empty_and_provider_failures(self):
        text=render_page(report([],('bing','google')))
        self.assertIn('No public search matches',text)
        self.assertIn('bing, google',text)
    def test_menu(self):
        self.assertIn('/dork deep',menu_text('help'))
        self.assertIn('Google',menu_text('sources'))


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        import bot
        from bot import command_directory
        self.original_catalog=command_directory.CATALOG
        self.stub=fake_modules()['bot.handlers']
        self.patchmod=patch.dict(sys.modules,fake_modules())
        self.patchmod.start()
        self.patchbot=patch.object(bot,'handlers',self.stub,create=True)
        self.patchbot.start()
    def tearDown(self):
        from bot import command_directory
        command_directory.CATALOG=self.original_catalog
        self.patchbot.stop()
        self.patchmod.stop()
    def test_catalogue_and_bot_menu(self):
        from bot import command_directory
        register_help_catalogue()
        register_bot_menu()
        names={entry.name for _,entries in command_directory.CATALOG for entry in entries}
        self.assertTrue({'dork','dorkhelp','dorksources','dorkstatus','dorkcover'}.issubset(names))
        self.assertIn('dork',{x[0] for x in self.stub.COMMON})
    def test_install_preserves_screen(self):
        app=FakeApplication()
        screen=app.handlers[0][2]
        controller=install(app,FakeHandlers())
        self.assertIs(app.handlers[0][2],screen)
        self.assertEqual(len([h for h in app.handlers[0] if getattr(h,'commands',None)=={'dork'}]),1)
        self.assertEqual(len([h for h in app.handlers[0] if isinstance(h,FakeCallbackQueryHandler)]),1)
        self.assertIsInstance(controller,ResearchDesk)
    def test_refuse_ambiguous_commands(self):
        app=FakeApplication(('dork','dork'))
        before=list(app.handlers[0])
        with self.assertRaisesRegex(RuntimeError,'Ambiguous'):
            install(app,FakeHandlers())
        self.assertEqual(app.handlers[0],before)
    def test_cache_and_expiry(self):
        desk=ResearchDesk(FakeHandlers())
        code=desk._save(-100012,report(),None,None)
        self.assertIn(code,desk.cache)
        self.assertEqual(len(code),10)
        desk.cache[code]=(0,*desk.cache[code][1:])
        desk._prune()
        self.assertNotIn(code,desk.cache)


if __name__=='__main__':
    unittest.main(verbosity=1)
