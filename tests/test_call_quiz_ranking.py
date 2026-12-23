import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace as NS

import pytest
from telegram import Update
from telegram.ext import Application, ApplicationHandlerStop

from bot import call_quiz_cards_v62754 as cards
from bot import group_isolation_v62836 as iso
from bot.quiz_cognitive import QuizStore
from bot.quiz_expansion_v62757 import engine as quiz

CHAT = -100500


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv('MEDIAGUARD_ALLOWED_GROUP_IDS', str(CHAT))
    monkeypatch.setenv('VOICE_CHAT_ID', str(CHAT))
    monkeypatch.setattr(iso, '_ACTIVE', None)
    drawn, said = [], []

    async def photo(*_): return None
    async def send_photo(**kw): drawn.append(kw['photo'].getvalue())
    async def send_message(**kw): said.append(kw['text'])
    monkeypatch.setattr(cards.CallQuizCards, '_photo', photo)
    service = NS(config=NS(data_dir=tmp_path), bot=NS(send_photo=send_photo, send_message=send_message),
                 voice=NS(cfg=NS(ready=True, chat_id=CHAT), driver=NS(alive=True, participant_status='ok')))
    return NS(service=service, drawn=drawn, said=said, dir=tmp_path)


def ask(module, name, uid, *args):
    user = NS(id=uid, full_name=f'U{uid}', first_name=f'U{uid}', username=None)
    update = NS(effective_chat=NS(id=CHAT, type='supergroup'), effective_user=user,
                effective_message=NS(reply_to_message=None, message_thread_id=None))

    async def go():
        with pytest.raises(ApplicationHandlerStop):
            await getattr(module, 'command_' + name)(update, NS(args=list(args)))
    return go()


def test_a_vote_reaches_the_quiz_card(world):
    """The real dispatcher: poll answers have no chat and used to die at the group filter."""
    async def run():
        app = Application.builder().token('1:a').build()
        app._initialized = True
        iso.install(app)
        quiz.install(app, world.service)
        cards.install(app, world.service)
        module, engine = world.service.call_quiz_cards_v62754, world.service.quiz_engine_v62757
        await ask(module, 'qw', 5)
        assert not world.drawn and "didn't answer any quiz" in world.said.pop()
        q = engine.reserve(CHAT, 'easy')
        engine.commit(q, 'P1', 10)

        async def vote(uid, option, poll='P1'):
            await app.process_update(Update.de_json(dict(update_id=1, poll_answer=dict(
                poll_id=poll, option_ids=[option], option_persistent_ids=[],
                user=dict(id=uid, is_bot=False, first_name=f'Name{uid}'))), None))
        wrong = (q.correct + 1) % 4
        await vote(5, q.correct)
        await vote(6, wrong)
        await vote(7, 0, poll='someone else')
        assert engine.score(CHAT, 5) == (1, 0) and engine.score(CHAT, 6) == (0, 1)
        assert cards.quiz_top(module.quiz_db_path, CHAT) == [(5, 1, 0), (6, 0, 1)]
        assert module.store.names(CHAT, [5, 6]) == {5: 'Name5', 6: 'Name6'}
        # Written answers count in the same table.
        QuizStore(module.quiz_db_path).record(CHAT, 11, 5, True)
        assert cards.read_quiz_score(module.quiz_db_path, CHAT, 5) == dict(correct=2, incorrect=0, rank=1, population=2)
        await ask(module, 'qw', 5)
        await ask(module, 'qw', 6, 'top')
        assert len(world.drawn) == 2 and not world.said
        await module.close()
    asyncio.run(run())


def test_call_time_card_top_and_plain_answers(world):
    async def run():
        module = cards.CallQuizCards(world.service)
        await ask(module, 'cw', 5)
        assert not world.drawn and 'no call time saved for u yet' in world.said.pop()
        world.service.voice.driver.alive = False
        await ask(module, 'cw', 5, 'top')
        assert 'offline' in world.said.pop()
        now = time.time()
        for minute in range(3):
            module.store.observe_participants(CHAT, [dict(user_id=5, name='Ana', username=''), dict(user_id=99)],
                                              now - 120 + 60 * minute, self_id=99)
        assert module.store.call_top(CHAT) == [(5, 120)]
        assert module.store.names(CHAT, [5]) == {5: 'Ana'}
        await ask(module, 'cw', 5)
        await ask(module, 'cw', 5, 'top')
        assert len(world.drawn) == 2 and not world.said
        await module.close()
    asyncio.run(run())


def test_broken_quiz_file_is_not_drawn_as_zeros(world):
    path = world.dir / 'x.sqlite3'
    sqlite3.connect(path).close()
    with pytest.raises(sqlite3.OperationalError):
        cards.read_quiz_score(path, CHAT, 5)


def test_worker_counts_members_without_being_in_the_call():
    pytest.importorskip('pyrogram')
    from bot.voice_worker_p3 import NativeEngine
    from pyrogram.raw.functions.channels import GetFullChannel

    class Client:
        is_connected, me, call = True, NS(id=99), NS(id=1, access_hash=2)

        async def resolve_peer(self, _): return NS(channel_id=500, access_hash=3)

        async def invoke(self, request):
            if isinstance(request, GetFullChannel):
                return NS(full_chat=NS(call=self.call))
            person = lambda uid, bot=False: NS(id=uid, first_name='\U0001F600' * 60, last_name=None, username='u', bot=bot)
            return NS(participants=[NS(peer=NS(user_id=u)) for u in (5, 8, 99)] + [NS(peer=NS(user_id=6), left=True)],
                      users=[person(5), person(8, True), person(99)], participants_next_offset='')
    engine = NativeEngine.__new__(NativeEngine)
    engine.cfg, engine.client, engine.connected = NS(chat_id=CHAT), Client(), False
    records, reason = asyncio.run(engine._mg55_participants())
    assert reason == 'ok' and [r['user_id'] for r in records] == [5]
    assert len(json.dumps(records)) < 1000
    engine._mg20_call_cache, engine.client.call = None, None
    assert asyncio.run(engine._mg55_participants()) == ([], 'no_call')
