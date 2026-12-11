"""Offline tests: no Telegram token, network access or aiosqlite required."""
import ast
import asyncio
import copy
from types import SimpleNamespace as NS
from io import BytesIO
from pathlib import Path
import tempfile
import unittest

from PIL import Image
from bot.research_hub.planner import (make_plan, render_dashboard, render_map, export_case,
                                      synthesise_case)
from bot.research_hub.publishing import case_nodes, visible_text


class ResearchDashboardTests(unittest.TestCase):
    def setUp(self):
        self.plan = make_plan('Teste de revisão operacional por osint framework do ex presidente Jair Messias Bolsonaro.')
        self.case = dict(id='7fcb74e451c8', title=self.plan['objective'], state='open',
                         owner=42, chat=-10012345, payload=dict(plan=self.plan, revision=2,
                         map_url='', notes=[], evidence=[], map_stale=False))

    def test_entity_specific_queries(self):
        self.assertEqual(self.plan['subject'], 'Jair Messias Bolsonaro')
        self.assertIn('"Jair Messias Bolsonaro"', self.plan['queries'][0])
        self.assertNotIn('Teste de revisão operacional', ' '.join(self.plan['queries']))

    def test_investigative_methods(self):
        methods = [method['name'] for method in self.plan['frameworks']]
        self.assertIn('ACH', methods)
        self.assertIn('5W1H', methods)
        self.assertIn('SIFT', methods)
        self.assertEqual(len(self.plan['branches']), 6)

    def test_synthesis_does_not_invent_findings(self):
        synthesis = synthesise_case(self.case)
        self.assertEqual(synthesis['status'], 'NOT ASSESSED')
        self.assertEqual(synthesis['confidence'], 'NOT ESTABLISHED')
        self.assertEqual(synthesis['claims'], [])

    def test_unverified_link_not_counted_as_confirmed(self):
        self.case['payload']['evidence'].append(dict(title='Archive', url='https://example.com/archive',
                  source='User-supplied public evidence; not independently verified'))
        result = synthesise_case(self.case)
        self.assertEqual(result['total_sources'], 1)
        self.assertEqual(result['domains'], 1)
        self.assertEqual(result['independently_verified'], 0)

    def test_telegram_panel_dark_and_valid(self):
        raw = render_dashboard(self.case)
        im = Image.open(BytesIO(raw))
        self.assertEqual(im.size, (1100, 720))
        self.assertEqual(im.getpixel((0, 0)), (4, 6, 12))
        self.assertLess(len(raw), 500_000)

    def test_list_panel(self):
        raw = render_dashboard(None, [dict(id=self.case['id'], title=self.case['title'], state='open')])
        im = Image.open(BytesIO(raw))
        self.assertEqual(im.size, (1100, 720))

    def test_deep_dark_mindmap_export(self):
        with tempfile.TemporaryDirectory() as d:
            img = render_map(self.case, Path(d) / 'map.png')
            self.assertEqual(Image.open(img).getpixel((0, 0)), (3, 5, 10))
            exported = export_case(self.case, Path(d) / 'export')
            self.assertTrue(exported.is_file())

    def test_public_map_reports_uncertainty(self):
        text = visible_text(case_nodes(self.case))
        self.assertIn('Analytical frameworks', text)
        self.assertIn('untested hypotheses', text.lower())
        self.assertIn('No evidence recorded', text)
        self.assertNotIn('Private notes are included', text)

    def test_navigation_actions_registered(self):
        source = (Path(__file__).parents[1] / 'bot/research_hub/runtime.py').read_text()
        tree = ast.parse(source)
        self.assertIn('rh:synth:', source)
        self.assertIn('rh:map:', source)
        self.assertIn('edit_message_media', source)
        self.assertIn('edit_message_caption', source)
        self.assertIn('panel_message', source)
        self.assertIn('"synth": synth_alias', source)
        self.assertTrue(tree)

    def test_one_panel_multiple_navigation_events_without_flood(self):
        """Execute the actual show_panel method with a local fake Bot API."""
        source = (Path(__file__).parents[1] / 'bot/research_hub/runtime.py').read_text()
        tree = ast.parse(source)
        hubclass = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Hub')
        method = copy.deepcopy(next(n for n in hubclass.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'show_panel'))
        method.decorator_list = []
        class MockMedia:
            def __init__(self, data, **kwargs): self.data = data
        class BadRequest(Exception): pass
        class Store:
            record = None
            async def panel(self, owner, chat): return self.record
            async def save_panel(self, owner, chat, msg, sig):
                self.record = {'message': msg, 'signature': sig}
        class Bot:
            def __init__(self): self.sends = 0; self.edits = 0; self.captions = 0
            async def send_photo(self, **kwargs):
                self.sends += 1
                return NS(message_id=77)
            async def edit_message_caption(self, **kwargs):
                self.captions += 1
                return NS(message_id=77)
            async def edit_message_media(self, **kwargs):
                self.edits += 1
                return NS(message_id=77)
        env = dict(asyncio=asyncio, render_dashboard=render_dashboard, InputMediaPhoto=MockMedia,
                   BadRequest=BadRequest, preview=lambda x: None)
        code = ast.Module(body=[ast.ClassDef(name='FakeHub', bases=[], keywords=[], body=[method], decorator_list=[])], type_ignores=[])
        ast.fix_missing_locations(code)
        exec(compile(code, '<extracted-method>', 'exec'), env)
        bot, store = Bot(), Store()
        fake = env['FakeHub']()
        fake.store, fake.panel_locks, fake.s = store, {}, NS(bot=bot)
        update = NS(effective_user=NS(id=8), effective_chat=NS(id=-19),
                    callback_query=None, effective_message=NS(message_thread_id=None))
        async def scenario():
            await fake.show_panel(update, 'Case #1', None, case=self.case)
            await fake.show_panel(update, 'Case #1', None, case=self.case)
            changed = copy.deepcopy(self.case)
            changed['payload']['revision'] = 3
            await fake.show_panel(update, 'Case #2', None, case=changed)
        asyncio.run(scenario())
        self.assertEqual(bot.sends, 1)
        self.assertEqual(bot.captions, 1)
        self.assertEqual(bot.edits, 1)

    def test_persistent_panels_and_db_isolation(self):
        store = (Path(__file__).parents[1] / 'bot/research_hub/store.py').read_text()
        self.assertIn('CREATE TABLE IF NOT EXISTS panels', store)
        self.assertIn('async def save_panel(', store)
        self.assertNotIn('DROP TABLE', store.upper())


if __name__ == '__main__':
    unittest.main()
