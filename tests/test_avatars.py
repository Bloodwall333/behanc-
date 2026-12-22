"""One photo source for every card: slow or broken network must not hide a face."""
import asyncio
import io
import os
import time
from types import SimpleNamespace as NS

import pytest
from PIL import Image
from telegram.error import RetryAfter, TimedOut

from bot import native_avatar_v62881 as av
from bot.profile_photos_v62842 import ranking_photos
from bot.temp_cleanup import purge, sweep


def jpeg(color):
    out = io.BytesIO()
    Image.new('RGB', (320, 320), color).save(out, 'JPEG')
    return out.getvalue()


RED, BLUE = jpeg('red'), jpeg('blue')


class Bot:
    token = '1:x'

    def __init__(self, photo=RED, unique='a', delay=0.0):
        self.photo, self.unique, self.delay = photo, unique, delay
        self.errors, self.calls, self.active, self.peak = [], 0, 0, 0

    async def _answer(self, value):
        self.calls += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        if self.errors:
            raise self.errors.pop(0)
        return value

    async def get_user_profile_photos(self, uid, **kw):
        rows = [[NS(file_id='f', file_unique_id=self.unique, width=320, height=320)]] if self.photo else []
        return await self._answer(NS(photos=rows))

    async def get_chat(self, uid, **kw):
        return await self._answer(NS(photo=None))

    async def get_file(self, fid, **kw):
        async def download_as_bytearray(**kw):
            return bytearray(self.photo)
        return await self._answer(NS(file_size=len(self.photo), download_as_bytearray=download_as_bytearray))


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setattr(av, 'DISK', tmp_path / 'cache' / 'avatars')
    real_sleep = asyncio.sleep
    monkeypatch.setattr(av.asyncio, 'sleep', lambda s: real_sleep(min(s, 0.2)))
    for store in (av._CACHE, av._PENDING, av._COOLDOWNS):
        store.clear()


async def settle():
    while av._PENDING:
        await asyncio.gather(*list(av._PENDING.values()), return_exceptions=True)
        await asyncio.sleep(0)


def test_one_network_error_is_retried():
    async def go():
        bot = Bot()
        bot.errors = [TimedOut()]
        assert await av.photo_bytes(bot, 1) == RED
    asyncio.run(go())


def test_failure_is_not_remembered_as_no_photo():
    async def go():
        bot = Bot()
        bot.errors = [TimedOut()] * 4
        assert await av.photo_bytes(bot, 1) is None
        entry = next(iter(av._CACHE.values()))
        assert entry[0] - time.monotonic() < 6
        av._CACHE.clear()
        assert await av.photo_bytes(bot, 1) == RED
    asyncio.run(go())


def test_empty_history_with_failed_getchat_is_not_confirmed():
    async def go():
        bot = Bot(photo=None)

        async def broken(uid, **kw):
            raise TimedOut()
        bot.get_chat = broken
        assert await av._fetch(bot, 1, False) == (None, False)
    asyncio.run(go())


def test_no_photo_is_remembered_and_old_copy_removed():
    async def go():
        av._disk_write(False, 1, 'a', RED)
        old = next(av.DISK.iterdir())
        os.utime(old, (1, 1))
        bot = Bot(photo=None)
        assert await av.photo_bytes(bot, 1) == RED          # yesterday's copy, refreshed behind
        await settle()
        assert await av.photo_bytes(bot, 1) is None and not list(av.DISK.iterdir())
        calls = bot.calls
        await av.photo_bytes(bot, 1)
        assert bot.calls == calls
    asyncio.run(go())


def test_stale_copy_survives_an_outage_and_updates_after():
    async def go():
        av._disk_write(False, 1, 'a', RED)
        os.utime(next(av.DISK.iterdir()), (time.time() - 90000,) * 2)
        bot = Bot(photo=BLUE, unique='b')
        bot.errors = [TimedOut()] * 4
        assert await av.photo_bytes(bot, 1) == RED
        await settle()
        assert await av.photo_bytes(bot, 1) == RED
        av._CACHE.clear()
        await av.photo_bytes(bot, 1)
        await settle()
        assert await av.photo_bytes(bot, 1) == BLUE
        assert len(list(av.DISK.iterdir())) == 1
    asyncio.run(go())


def test_flood_wait_still_serves_the_disk():
    async def go():
        bot = Bot()
        bot.errors = [RetryAfter(50)]
        assert await av.photo_bytes(bot, 1) is None
        av._disk_write(False, 2, 'z', BLUE)
        calls = bot.calls
        assert await av.photo_bytes(bot, 2) == BLUE and bot.calls == calls
    asyncio.run(go())


def test_card_wait_is_capped_but_the_download_goes_on():
    async def go():
        bot = Bot(delay=0.1)
        assert await av.photo_bytes(bot, 1, wait=0.05) is None
        await settle()
        assert await av.photo_bytes(bot, 1, wait=0.05) == RED
    asyncio.run(go())


def test_ranking_is_complete_and_bounded():
    async def go():
        bot = Bot(delay=0.05)
        got = await ranking_photos(NS(avatar=lambda uid: av.photo_bytes(bot, uid)), [{'user_id': i} for i in range(1, 11)])
        assert all(got[i] == RED for i in range(1, 11)) and bot.peak <= 6
    asyncio.run(go())


def test_cleanup_keeps_photos(tmp_path):
    av._disk_write(False, 1, 'a', RED)
    os.utime(next(av.DISK.iterdir()), (time.time() - 5 * 86400,) * 2)
    empty = tmp_path / 'tmp'
    empty.mkdir()
    purge(tmp_path, tmp_dir=empty)
    sweep(tmp_path, tmp_dir=empty)
    assert len(list(av.DISK.iterdir())) == 1
