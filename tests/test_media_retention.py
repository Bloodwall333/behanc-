"""/delc queue: restart, 429, dead network, missing right, files/albums, >47 h, own media, pins."""
import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest
from telegram.error import BadRequest, RetryAfter, TimedOut

from bot import own_media_retention_v62713 as own
from bot.behanc_media_retention_v62950.runtime import Retention, media_type

CHAT = -1001


class Bot:
    id = 7

    def __init__(self):
        self.batch, self.single, self.script, self.right = [], [], [], True

    def _next(self):
        step = self.script.pop(0) if self.script else None
        if step is not None:
            raise step

    async def delete_messages(self, chat_id, message_ids, **kw):
        self.batch.append(list(message_ids))
        self._next()
        return True

    async def delete_message(self, chat_id, message_id, **kw):
        self.single.append(message_id)
        self._next()
        return True

    async def get_chat_member(self, chat, user, **kw):
        return NS(status='administrator', can_delete_messages=self.right)


class DB:
    exempt = set()

    async def is_exempt(self, chat, user):
        return user in self.exempt


def manager(tmp_path, bot=None):
    bot = bot or Bot()
    service = NS(config=NS(data_dir=tmp_path), db=DB(), bot=bot)
    m = Retention(NS(r=NS(app=None, bot=bot, owner=1, s=service, allowed=lambda c: c == CHAT)))

    async def ready():                     # the loop is driven by hand in tests
        if not m._started:
            await m.store.call('init')
            m._started = True
    m.start = ready
    return m


def message(mid, *, age=0, user=NS(id=5, is_bot=False), **kw):
    return NS(message_id=mid, date=datetime.fromtimestamp(time.time() - age, timezone.utc), from_user=user,
              chat=NS(id=CHAT, type='supergroup'), **kw)


def update(msg=None, **kw):
    return NS(message=msg, effective_chat=NS(id=CHAT, type='supergroup'), **kw)


async def on(m, seconds=300):
    await m.start()
    await m.store.call('set', CHAT, True, seconds)


async def jobs(m):
    return {r['mid']: r for r in await m.store.call('due', time.time() + 10 ** 7, 1000)}


def run(coro):
    return asyncio.run(coro)


def test_files_albums_and_senders(tmp_path):
    async def go():
        m = manager(tmp_path)
        await on(m)
        clip = NS(mime_type='video/mp4', file_name='a.mp4')
        await m.observe(update(message(1, document=clip)), None)
        await m.observe(update(message(2, document=NS(mime_type='application/zip', file_name='a.zip'))), None)
        for mid in (3, 4, 5):
            await m.observe(update(message(mid, photo=[1], media_group_id='g', caption='/d')), None)
        anonymous = NS(id=1087968824, is_bot=True)
        await m.observe(update(message(6, video=1, user=anonymous, sender_chat=NS(id=CHAT))), None)
        await m.observe(update(message(7, photo=[1], sender_chat=NS(id=-5), is_automatic_forward=True)), None)
        DB.exempt = {99}
        await m.observe(update(message(8, photo=[1], user=NS(id=99, is_bot=False))), None)
        DB.exempt = set()
        assert set(await jobs(m)) == {1, 3, 4, 5, 6}
        await m.observe(update(message(9, pinned_message=NS(message_id=4))), None)
        assert set(await jobs(m)) == {1, 3, 5, 6}
    run(go())


def test_restart_with_overdue_jobs_uses_one_call(tmp_path):
    async def go():
        m = manager(tmp_path)
        await on(m, 60)
        now = time.time()
        for mid in range(1, 151):
            await m.store.call('enqueue', CHAT, mid, 'photo', now - 500, now - 600)
        again = manager(tmp_path)           # a new process on the same file
        await again.start()
        await again.tick()
        await again.tick()
        assert [len(b) for b in again.bot.batch] == [100, 50]
        assert not await jobs(again)
    run(go())


@pytest.mark.parametrize('error', [RetryAfter(30), TimedOut()])
def test_flood_and_network_keep_every_job(tmp_path, error):
    async def go():
        m = manager(tmp_path)
        await on(m, 1)
        now = time.time()
        for mid in (1, 2, 3):
            await m.store.call('enqueue', CHAT, mid, 'video', now - 5, now - 6)
        m.bot.script = [error]
        await m.tick()
        assert len(m.bot.batch) == 1 and not m.bot.single
        assert await m.tick() > 0 and len(m.bot.batch) == 1      # paused, no hammering
        assert set(await jobs(m)) == {1, 2, 3}
        m._pause_until = 0
        await m.tick()
        assert not await jobs(m)
    run(go())


def test_missing_right_is_named_and_resumes(tmp_path):
    async def go():
        m = manager(tmp_path)
        await on(m, 1)
        now = time.time()
        for mid in (1, 2, 3):
            await m.store.call('enqueue', CHAT, mid, 'video', now - 100, now - 101)
        m.bot.right = False
        m.bot.script = [BadRequest("Message can't be deleted"), BadRequest("Message can't be deleted")]
        await m.tick()
        assert m.bot.single == [1]                               # did not ask for 2 and 3
        text = await m.status_text(CHAT)
        assert 'delete messages' in text and '3 waiting, 3 of them late' in text
        await m.tick()
        assert m.bot.single == [1]                               # parked
        m.bot.right = True
        await m.observe(update(my_chat_member=object()), None)
        await m.tick()
        assert not await jobs(m)
    run(go())


def test_old_jobs_are_tried_and_refusal_is_reported(tmp_path):
    async def go():
        m = manager(tmp_path)
        await on(m, 60)
        old = time.time() - 60 * 3600
        await m.store.call('enqueue', CHAT, 1, 'photo', old + 60, old)
        await m.store.call('enqueue', CHAT, 2, 'photo', old + 60, old)
        m.bot.script = [None, BadRequest("Message can't be deleted")]
        await m.tick()
        assert m.bot.single == [1, 2] and not m.bot.batch
        assert (await m.store.call('stats', CHAT))['failed'] == {'too_old': 1}
        assert 'older than 48h' in await m.status_text(CHAT)
    run(go())


def test_one_refused_message_does_not_block_the_rest(tmp_path):
    async def go():
        m = manager(tmp_path)
        await on(m, 1)
        now = time.time()
        for mid in (1, 2, 3):
            await m.store.call('enqueue', CHAT, mid, 'video', now - 5, now - 6)
        m.bot.script = [BadRequest('x'), BadRequest("Message can't be deleted"), BadRequest('Message to delete not found')]
        await m.tick()
        assert m.bot.single == [1, 2, 3]
        assert not await jobs(m) and (await m.store.call('stats', CHAT))['failed'] == {'refused': 1}
    run(go())


def test_own_media_follows_delc(tmp_path):
    async def go():
        m = manager(tmp_path)
        service = m.runtime.s
        await on(m, 60)
        card = message(20, photo=[1])
        assert await own.record_outgoing(service, card) == 1
        assert await own.record_outgoing(service, [message(21, video=1), message(22, photo=[1])]) == 2
        await m.store.call('set', CHAT, False, 60)
        assert await own.record_outgoing(service, message(23, photo=[1])) == 0
        assert set(await jobs(m)) == {20, 21, 22}
    run(go())


def test_open_quiz_photo_waits(tmp_path):
    async def go():
        m = manager(tmp_path)
        await on(m, 1)
        now = time.time()
        await m.store.call('enqueue', CHAT, 1, 'photo', now - 5, now - 6)
        m.runtime.s.quiz_photo_guard_v62759 = NS(_deadline=lambda c, i: ('active', time.time() + 60, None))
        await m.tick()
        assert not m.bot.single and not m.bot.batch and set(await jobs(m)) == {1}
    run(go())


def test_new_timer_applies_to_waiting_media(tmp_path):
    async def go():
        m = manager(tmp_path)
        await on(m, 3600)
        await m.observe(update(message(1, age=600, voice=1)), None)
        assert not await m.store.call('due', time.time() + 60, 10)
        await m.store.call('set', CHAT, True, 300)
        assert len(await m.store.call('due', time.time(), 10)) == 1
    run(go())


def test_document_kinds():
    assert media_type(NS(document=NS(mime_type=None, file_name='IMG.JPG'))) == 'document'
    assert media_type(NS(document=NS(mime_type='application/pdf', file_name='a.pdf'))) is None


def test_old_panel_queue_stands_down_once_delc_is_used(tmp_path):
    async def go():
        from bot.moderation import Moderation
        m = manager(tmp_path)
        legacy = Moderation(m.runtime.s)
        await m.start()
        assert not await legacy._delc_owns(CHAT)
        await m.store.call('set', CHAT, False, 60)
        assert await legacy._delc_owns(CHAT)
    run(go())
