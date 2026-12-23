import asyncio
from types import SimpleNamespace

from bot import portable_env
from bot.ui import loading


def test_loading_placeholder_is_sent_once_and_deleted(monkeypatch):
    monkeypatch.setattr(loading, 'DELAY', 0)
    events = []

    class Holder:
        async def delete(self):
            events.append('deleted')

    async def reply_text(text, **kwargs):
        events.append(text)
        return Holder()

    async def handler(update, context):
        await asyncio.sleep(slow.pop(0))
        events.append('rendered')

    async def scenario():
        await wrapped(update, None)
        await loading.wrap(handler)(update, None)  # duplicate handler for the same update
        await asyncio.gather(*loading._tasks)

    slow = [.05, 0]
    update = SimpleNamespace(update_id=7, effective_message=SimpleNamespace(reply_text=reply_text))
    wrapped = loading.wrap(handler)
    asyncio.run(scenario())
    assert events[0] == 'Loading…' and sorted(events) == ['Loading…', 'deleted', 'rendered', 'rendered']


def test_a_quick_card_sends_no_placeholder():
    sent = []

    async def reply_text(text, **kwargs):
        sent.append(text)

    async def handler(update, context):
        return 'card'

    update = SimpleNamespace(update_id=8, effective_message=SimpleNamespace(reply_text=reply_text))

    async def scenario():
        assert await loading.wrap(handler)(update, None) == 'card'
        await asyncio.gather(*loading._tasks)
    asyncio.run(scenario())
    assert sent == []


def test_termux_env_wins_over_ubuntu_copy(tmp_path, monkeypatch):
    termux = tmp_path / 'termux'
    (termux / 'behanc').mkdir(parents=True)
    (termux / 'behanc' / '.env').write_text('BOT_TOKEN=1:a\n')
    monkeypatch.setattr(portable_env, 'TERMUX_HOME', termux)
    monkeypatch.delenv('BEHANC_ENV', raising=False)
    assert portable_env.env_file() == termux / 'behanc' / '.env'
