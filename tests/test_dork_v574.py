"""Offline UI and regression tests: Telegraph-rich preview + paginated public links."""
import asyncio
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

from bot.public_search_v572 import SearchHit
from bot.dork_search_v573 import ResearchBundle, build_telegraph_nodes
from bot.dork_runtime_v573 import (render_page, report_preview_kwargs,
    edit_with_telegraph_card, ResearchDesk, PAGE_SIZE, menu_text)

REPORT = 'https://telegra.ph/MediaGuard-Research-10-15'


def example(count=12):
    return ResearchBundle('fbi archives', 'archives', 'deep', tuple(
        SearchHit(f'Archived source {i}', f'https://example.org/source/{i}',
                  'Public record and archival description', 'Archive index')
        for i in range(count)), ('archive',), (), 1.0, '15 Oct 2026, 00:00 UTC')


class BadRequest(Exception):
    pass


class LinkPreviewOptions:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class FakeButton:
    def __init__(self, label, callback_data=None, url=None):
        self.text = label
        self.callback_data = callback_data
        self.url = url


class FakeMarkup:
    def __init__(self, rows):
        self.inline_keyboard = rows


class FakeFacade:
    def __init__(self, **kwargs):
        self.s = types.SimpleNamespace(web=object())


class TelegramPresentationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tg = types.ModuleType('telegram')
        tg.LinkPreviewOptions = LinkPreviewOptions
        tg.InlineKeyboardButton = FakeButton
        tg.InlineKeyboardMarkup = FakeMarkup
        errors = types.ModuleType('telegram.error')
        errors.BadRequest = BadRequest
        tg.error = errors
        self.modules = patch.dict(sys.modules, {'telegram':tg, 'telegram.error':errors})
        self.modules.start()
        self.env = patch.dict(os.environ, {'DORK_PREVIEW_STYLE':'large'})
        self.env.start()

    def tearDown(self):
        self.modules.stop()
        self.env.stop()

    def test_preview_controls_large_above_text(self):
        opts = report_preview_kwargs(REPORT)
        preview = opts['link_preview_options']
        self.assertTrue(preview.prefer_large_media)
        self.assertTrue(preview.show_above_text)
        self.assertFalse(preview.is_disabled)
        self.assertEqual(preview.url, REPORT)
        self.assertNotIn('disable_web_page_preview', opts)

    def test_telegraph_link_on_each_page(self):
        for page in range(3):
            output=render_page(example(),page,REPORT)
            self.assertEqual(output.count(REPORT),1)
            self.assertIn('Complete Telegraph report',output)
            self.assertIn(f'Page {page+1}/3',output)
            self.assertIn(f'source/{page*PAGE_SIZE}',output)
            self.assertNotIn('source/99',output)
            self.assertLess(len(output),3800)

    async def test_telegram_card_and_links_same_message(self):
        body=render_page(example(),0,REPORT)
        edit=AsyncMock()
        await edit_with_telegraph_card(edit,body,report_url=REPORT,reply_markup=object())
        self.assertEqual(edit.await_count,1)
        args, kwargs=edit.await_args
        self.assertIn('source/0',args[0])
        self.assertIn(REPORT,args[0])
        self.assertIn('link_preview_options', kwargs)
        self.assertNotIn('disable_web_page_preview',kwargs)

    async def test_telegraph_failure_shows_search_results(self):
        text=render_page(example(),0,publisher_error='SearchFailure')
        self.assertIn('source/0',text)
        self.assertNotIn(REPORT,text)
        edit=AsyncMock()
        await edit_with_telegraph_card(edit,text,report_url=None)
        self.assertTrue(edit.await_args.kwargs['disable_web_page_preview'])

    async def test_bad_preview_option_fallback_does_not_lose_results(self):
        edit=AsyncMock(side_effect=[BadRequest('link preview option invalid'),None])
        text=render_page(example(),1,REPORT)
        await edit_with_telegraph_card(edit,text,report_url=REPORT)
        self.assertEqual(edit.await_count,2)
        self.assertEqual(edit.await_args.kwargs['disable_web_page_preview'],False)
        self.assertIn(REPORT,edit.await_args.args[0])
        self.assertIn('source/5',edit.await_args.args[0])

    async def test_non_preview_error_must_not_retry(self):
        edit=AsyncMock(side_effect=BadRequest('Cant parse entities'))
        with self.assertRaises(BadRequest):
            await edit_with_telegraph_card(edit,render_page(example(),0,REPORT),report_url=REPORT)
        self.assertEqual(edit.await_count,1)

    def test_reject_non_telegraph_report_url(self):
        for url in ('http://telegra.ph/a','https://telegra.ph.evil.org/a','https://example.com/a','https://telegra.ph/'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                render_page(example(),0,url)

    def test_telegraph_html_image_remains(self):
        nodes=build_telegraph_nodes(example(), 'https://example.org/cover.jpg')
        self.assertEqual(nodes[0]['tag'],'figure')
        self.assertIn('cover.jpg',str(nodes[0]))
        self.assertEqual(len([n for n in nodes if n['tag']=='h4']),len(example().hits))

    async def test_live_navigation_keeps_card(self):
        from bot.dork_runtime_v573 import ResearchDesk
        desk=ResearchDesk(FakeFacade())
        code=desk._save(-10012,example(),REPORT,None)
        q=types.SimpleNamespace(
            data=f'd573:{code}:1',message=types.SimpleNamespace(chat_id=-10012),
            answer=AsyncMock(),edit_message_text=AsyncMock())
        update=types.SimpleNamespace(callback_query=q)
        await desk.page_callback(update,types.SimpleNamespace())
        self.assertEqual(q.edit_message_text.await_count,1)
        args,kwargs=q.edit_message_text.await_args
        self.assertIn('Page 2/3',args[0])
        self.assertIn(REPORT,args[0])
        self.assertEqual(kwargs['link_preview_options'].url, REPORT)
        rows=kwargs['reply_markup'].inline_keyboard
        self.assertEqual(rows[-1][0].url,REPORT)

    def test_help_explains_telegraph(self):
        self.assertIn('Telegraph preview card',menu_text('help'))
        self.assertIn('/dork deep',menu_text('help'))


if __name__ == '__main__':
    unittest.main(verbosity=1)
