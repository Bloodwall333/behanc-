import asyncio
from types import SimpleNamespace

from bot import portable_env
from bot.ui import loading


def test_loading_placeholder_is_sent_once_and_deleted():
    events = []

    class Holder:
        async def delete(self):
            events.append('deleted')

    async def reply_text(text, **kwargs):
        events.append(text)
        return Holder()

    async def handler(update, context):
        events.append('rendered')

    update = SimpleNamespace(update_id=7, effective_message=SimpleNamespace(reply_text=reply_text))
    wrapped = loading.wrap(handler)
    asyncio.run(wrapped(update, None))
    asyncio.run(loading.wrap(handler)(update, None))  # duplicate handler for the same update
    assert events == ['Loading…', 'rendered', 'deleted', 'rendered']


def test_termux_env_wins_over_ubuntu_copy(tmp_path, monkeypatch):
    termux = tmp_path / 'termux'
    (termux / 'behanc').mkdir(parents=True)
    (termux / 'behanc' / '.env').write_text('BOT_TOKEN=1:a\n')
    monkeypatch.setattr(portable_env, 'TERMUX_HOME', termux)
    monkeypatch.delenv('BEHANC_ENV', raising=False)
    assert portable_env.env_file() == termux / 'behanc' / '.env'
