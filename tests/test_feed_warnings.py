"""The NASA feed is valid; one miss is not a warning."""
import asyncio
import logging
from types import SimpleNamespace as NS

import pytest

from bot.news import News
from bot.recovery_v6269 import FeedGuard, is_valid_feed

ITEM = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>NASA</title><item><title>x</title>'
        b'<description><![CDATA[<p><!DOCTYPE html PUBLIC "x"><br /></p>]]></description></item></channel></rss>')
URL = 'https://www.nasa.gov/feed/'


def test_doctype_inside_an_article_is_fine_but_a_real_dtd_is_not():
    assert is_valid_feed(ITEM)
    assert not is_valid_feed(b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY a "b">]><rss></rss>')
    assert not is_valid_feed(b'<!DOCTYPE html><html></html>')


def test_not_modified_is_success():
    async def delegate(url, **kw):
        return b'', {}, 304
    assert asyncio.run(FeedGuard(delegate)(URL))[2] == 304


def test_error_status_still_fails():
    async def delegate(url, **kw):
        return ITEM, {}, 500
    with pytest.raises(ValueError):
        asyncio.run(FeedGuard(delegate)(URL))


def test_only_the_third_miss_is_recorded(caplog):
    async def go():
        recorded = []

        async def record(*args):
            recorded.append(args)

        async def down(*a, **k):
            raise ValueError('x')
        news = News(NS(web=NS(bytes=down), errors=NS(record=record)))
        await news.open()
        for _ in range(6):
            news._feed_retry_after.clear()
            await news.fetch_one({'url': URL, 'name': 'NASA News'})
        assert len(recorded) == 1
    with caplog.at_level(logging.WARNING):
        asyncio.run(go())
    assert not caplog.records
