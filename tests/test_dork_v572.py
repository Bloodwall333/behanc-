"""Dependency-light MediaGuard V5.7.2 regression tests; no Telegram/network access."""
import asyncio
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from bot.public_search_v572 import (SearchHit, dedupe, parse_args,
                                     telegraph_nodes, clean_url)
from bot.dork_preview_v572 import render_report
from bot.dork_runtime_v572 import (SearchFacade, install, _refresh_help_catalogue)


class FakeCommandHandler:
    def __init__(self, command, callback):
        self.commands = frozenset([command] if isinstance(command, str) else command)
        self.callback = callback


class FakeApplication:
    def __init__(self, commands=('start','screen')):
        self.handlers = {0: [FakeCommandHandler(name, object()) for name in commands]}


class FakeHandlers:
    def __init__(self):
        self.s = types.SimpleNamespace(web=object())
    async def is_admin(self, update):
        return True


def fake_modules():
    ext = types.ModuleType('telegram.ext')
    ext.CommandHandler = FakeCommandHandler
    installed_handlers = types.ModuleType('bot.handlers')
    installed_handlers.protected = lambda func: func
    return {'telegram.ext':ext, 'bot.handlers':installed_handlers}


class PublicReportTests(unittest.TestCase):
    def test_parse_web(self):
        self.assertEqual(parse_args(['technology','report']), ('technology report','web'))

    def test_parse_modes(self):
        self.assertEqual(parse_args(['docs','economics']), ('economics','docs'))

    def test_blank_query(self):
        with self.assertRaises(ValueError): parse_args([])

    def test_public_url_validation(self):
        self.assertIsNone(clean_url('http://localhost/secret'))
        self.assertIsNone(clean_url('https://127.0.0.1/private'))
        self.assertEqual(clean_url('https://example.com/doc.pdf'), 'https://example.com/doc.pdf')

    def test_deduplicate(self):
        hits = [SearchHit('A','https://example.com/x'), SearchHit('B','https://example.com/x#top')]
        self.assertEqual(len(dedupe(hits)), 1)

    def test_telegraph_nodes_with_cover(self):
        hits = [SearchHit('Title','https://example.com/research','Public summary')]
        nodes = telegraph_nodes('topic', hits, 'Bing', 'https://cdn.example.org/cover.jpg')
        self.assertEqual(nodes[0]['tag'], 'figure')
        self.assertEqual(nodes[0]['children'][0]['attrs']['src'],'https://cdn.example.org/cover.jpg')

    def test_report_one_url_and_html_escape(self):
        text = render_report('<value>', 3, 'Bing', 'https://telegra.ph/Test-10-14')
        self.assertEqual(text.count('https://telegra.ph/Test-10-14'), 1)
        self.assertIn('&lt;value&gt;', text)
        self.assertIn('RESULTS',text)

    def test_untrusted_report_url_rejected(self):
        with self.assertRaises(ValueError):
            render_report('query', 1, 'Bing', 'https://example.com/research')


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        from bot import command_directory
        self.catalogue = command_directory.CATALOG

    def tearDown(self):
        from bot import command_directory
        command_directory.CATALOG = self.catalogue

    def test_register_when_missing(self):
        app = FakeApplication()
        original = list(app.handlers[0])
        with patch.dict(sys.modules, fake_modules()):
            install(app, FakeHandlers())
        self.assertEqual(app.handlers[0][:2], original)
        self.assertEqual(app.handlers[0][-2].commands, frozenset({'dork'}))
        self.assertEqual(app.handlers[0][-1].commands, frozenset({'dorkcover'}))
        from bot import command_directory
        self.assertTrue(any('dork' in item.commands for item in app.handlers[0]))
        self.assertTrue(any('dorkcover' in item.commands for item in app.handlers[0]))

    def test_replace_existing_without_duplicates(self):
        app = FakeApplication(('help', 'dork', 'screen', 'dorkcover'))
        help_before, screen_before = app.handlers[0][0], app.handlers[0][2]
        with patch.dict(sys.modules, fake_modules()):
            install(app, FakeHandlers())
        self.assertEqual(len(app.handlers[0]),4)
        self.assertIs(app.handlers[0][0],help_before)
        self.assertIs(app.handlers[0][2],screen_before)

    def test_duplicate_registration_safe_failure(self):
        app = FakeApplication(('dork','dork','screen'))
        old = list(app.handlers[0])
        with patch.dict(sys.modules, fake_modules()):
            with self.assertRaisesRegex(RuntimeError,'Ambiguous'):
                install(app, FakeHandlers())
        self.assertEqual(app.handlers[0], old)

    def test_existing_multi_command_registration_rejected(self):
        app = FakeApplication(('start','screen'))
        app.handlers[0].append(FakeCommandHandler(['dork','another'], object()))
        with patch.dict(sys.modules, fake_modules()):
            with self.assertRaisesRegex(RuntimeError,'Ambiguous'):
                install(app, FakeHandlers())

    def test_facade_url_storage(self):
        with tempfile.TemporaryDirectory() as folder:
            from bot.public_search_v572 import PublicSearch
            search = PublicSearch(web=object(),account_file=Path(folder)/'account.json')
            facade = SearchFacade(search)
            self.assertEqual(facade.set_cover_url(-10042, 'https://cdn.example.com/image.jpg'),
                             'https://cdn.example.com/image.jpg')
            self.assertEqual(facade.cover_url_for(-10042),'https://cdn.example.com/image.jpg')
            with self.assertRaises(ValueError):
                facade.set_cover_url(-10042,'http://localhost/secret')
            self.assertEqual(facade.cover_url_for(-10042),'https://cdn.example.com/image.jpg')
            facade.remove_cover(-10042)
            self.assertIsNone(facade.cover_url_for(-10042))

    def test_help_contains_dork(self):
        from bot import command_directory
        _refresh_help_catalogue()
        names={x.name for _, group in command_directory.CATALOG for x in group}
        self.assertIn('dork', names)
        self.assertIn('dorkcover', names)


if __name__ == '__main__':
    unittest.main(verbosity=1)
