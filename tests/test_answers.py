"""A command never ends in silence when the reason is known (bot/answers.py)."""
import asyncio
import datetime as dt
from types import SimpleNamespace as NS

import pytest
from telegram.error import BadRequest, TimedOut

from bot import answers
from bot.behanc_v62862.presentation import split_html
from bot.responsive_v62852.rate import ResponsiveLimiter
from bot.task_supervisor import TaskSupervisor


def guard(names=('w', 'free', 'find', 'clear'), role='member'):
    async def get_chat_member(chat, uid):
        return NS(status=role)
    app = NS(bot=NS(username='b_bot', get_chat_member=get_chat_member),
             handlers={0: [NS(commands=frozenset(names))]})
    return answers.Answers(app, NS(multigroup=NS(is_allowed=lambda cid: cid == -1)))


def update(text, chat=-1, uid=5, age=0):
    said = []

    async def reply_text(value, **kw):
        said.append(value)
    msg = NS(text=text, date=dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age), reply_text=reply_text)
    return NS(message=msg, effective_message=msg, effective_user=NS(id=uid, is_bot=False),
              effective_chat=NS(id=chat, type='private' if chat > 0 else 'supergroup')), said


async def settle(g, text, shown=False, before=None, **kw):
    up, said = update(text, **kw)
    name = g.command(up)
    if name is None:
        return None
    mark = answers.Mark()
    mark.shown = shown
    if before:
        g.recent[(up.effective_chat.id, name)] = before
    g.follow(up, name, mark)
    await asyncio.gather(*g.tasks)
    return said


async def test_known_reasons_are_told_once():
    import time
    g = guard()
    assert await settle(g, '/w', chat=5) == ['/w only works in a group']
    assert await settle(g, '/free') == ['/free is for admins only']
    assert await settle(g, '/free') == []                      # one notice per person and command
    assert 'was just used' in (await settle(g, '/w', before=time.monotonic()))[0]
    assert await settle(g, '/w', shown=True, uid=6) == []


async def test_a_failed_card_says_so():
    assert await settle(guard(), '/w') == ["couldn't make /w this time, try again in a bit"]


async def test_unknown_reasons_and_strangers_stay_quiet():
    g = guard()
    assert await settle(g, '/find') == []                      # logged as SILENT COMMAND, no invented reason
    assert await settle(g, '/clear') == []
    assert await settle(g, '/free', chat=-2) == []             # a group the bot does not serve
    assert await settle(g, '/other') is None                   # another bot's command
    assert await settle(g, '/w@other_bot') is None
    assert await settle(g, '/w', age=600) is None              # offline backlog


async def test_limiter_marks_answers_but_not_rejections_or_placeholders():
    limiter, mark = ResponsiveLimiter(), answers.Mark()
    token = answers._mark.set(mark)
    try:
        async def send(exc=None):
            async def call():
                if exc:
                    raise exc
            try:
                await limiter.process_request(call, (), {}, 'sendMessage', {'chat_id': -1}, None)
            except Exception:
                pass
        await send(BadRequest('no'))
        assert not mark.shown

        async def placeholder():
            answers.hide()
            await send()
        await asyncio.create_task(placeholder())
        assert not mark.shown
        await asyncio.create_task(send(TimedOut()))            # may have arrived: do not add a second message
        assert mark.shown
    finally:
        answers._mark.reset(token)


async def test_a_second_message_does_not_wait_a_full_second():
    limiter = ResponsiveLimiter()

    async def call():
        return True
    start = asyncio.get_running_loop().time()
    for _ in range(3):
        await limiter.process_request(call, (), {}, 'sendPhoto', {'chat_id': -1}, None)
    assert asyncio.get_running_loop().time() - start < .3
    assert not limiter.free(-1)


def test_long_help_breaks_between_lines():
    text = '<b>x</b>\n' + '\n'.join(f'/cmd{i} — does thing {i}' for i in range(400))
    parts = split_html(text)
    assert len(parts) > 1 and '\n'.join(parts) == text


async def test_a_service_that_keeps_failing_rests_and_comes_back():
    calls = []

    async def service():
        calls.append(1)
        if len(calls) <= 4:
            raise OSError('network')
        await asyncio.sleep(60)
    sup = TaskSupervisor(max_backoff=0, rest=.01)
    task = asyncio.create_task(sup.run('cleanup', service))
    await asyncio.sleep(.2)
    assert len(calls) == 5 and sup.states['cleanup']['status'] == 'running'
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_reputation_tag_holders_keep_the_member_commands():
    from bot.behanc_v62864.runtime import PUBLIC, Runtime
    from telegram.ext import ApplicationHandlerStop
    assert {'gc', 'stats', 'streak', 'chess', 'css'} <= PUBLIC and not {'rules', 'delc'} & PUBLIC
    said, asked = [], []

    async def get_chat_member(chat, uid):
        asked.append(uid)
        return NS(status='member')

    async def say(update, text):
        said.append(text)
    names = {'gc': [], 'delc': []}
    r = Runtime.__new__(Runtime)
    r.r = NS(allowed=lambda cid: True, command_name=lambda u: u.effective_message.text[1:], owner=1,
             app=NS(handlers={0: [NS(commands=frozenset(names))]}), bot=NS(get_chat_member=get_chat_member))
    r.rep, r.ready, r.say = NS(managed={(-1, 5)}), True, say

    def up(text, uid):
        return NS(effective_chat=NS(id=-1, type='supergroup'), effective_user=NS(id=uid), callback_query=None,
                  effective_message=NS(text=text))
    await r.guard(up('/gc', 5), None)          # tag holder: allowed
    await r.guard(up('/gc', 6), None)
    assert not said and not asked              # and nobody waits for Telegram
    with pytest.raises(ApplicationHandlerStop):
        await r.guard(up('/delc', 5), None)
    assert said


async def test_reputation_tag_does_not_cancel_a_mute_grant():
    """/g mute, then /m: "this action requires a staff administrator" (the owner's report)."""
    from bot.behanc_v62864.runtime import Runtime
    from telegram.ext import ApplicationHandlerStop
    said, alerts = [], []

    async def say(update, text):
        said.append(text)

    async def answer(text='', **kw):
        alerts.append(text)
    r = Runtime.__new__(Runtime)
    r.r = NS(allowed=lambda cid: True, command_name=lambda u: u.effective_message.text.lstrip('/'), owner=1,
             app=NS(handlers={0: [NS(commands=frozenset({'m', '.m', 'k', 'delc'}))]}))
    r.rep, r.ready, r.say = NS(managed={(-1, 5)}), True, say

    def up(text='', data=None):
        return NS(effective_chat=NS(id=-1, type='supergroup'), effective_user=NS(id=5),
                  effective_message=NS(text=text), callback_query=NS(data=data, answer=answer) if data else None)
    for text in ('/m', '.m', '/k'):
        await r.guard(up(text), None)
    for data in ('mgmod:unmute:9', 'g:abc:0'):
        await r.guard(up(data=data), None)
    assert not said and not alerts
    for bad in (up('/delc'), up(data='c:-1:3:enabled:1')):
        with pytest.raises(ApplicationHandlerStop):
            await r.guard(bad, None)


async def test_call_time_waits_out_a_flood():
    from bot.voice_worker_p3 import NativeEngine
    calls = []

    class FloodWait(Exception):
        value = 300

    async def members():
        calls.append(1)
        raise FloodWait
    e = NativeEngine.__new__(NativeEngine)
    e.client, e._call_members = NS(is_connected=True), members
    assert (await e._mg55_participants())[1] == 'FloodWait'
    assert (await e._mg55_participants()) == (None, 'flood_wait') and len(calls) == 1


async def test_a_delegate_is_never_told_the_command_is_for_admins():
    assert await settle(guard(names=('m', 'ban')), '/m') == []


async def test_notices_leave_room_for_real_answers():
    import time
    g = guard()
    told = [bool(await settle(g, '/w', uid=uid, before=time.monotonic())) for uid in range(10, 20)]
    assert sum(told) == answers.NOTICES_PER_MINUTE
