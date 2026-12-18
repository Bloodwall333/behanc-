import asyncio

from telegram.error import Conflict

from bot import core_bootstrap_v62877 as core


def test_bootstrap_conflict_retries_until_the_token_is_ours(monkeypatch):
    calls = []

    class Updater:
        running = False

        async def start_polling(self, **kwargs):
            calls.append(kwargs)
            if len(calls) < 3:
                raise Conflict('terminated by other getUpdates request')
            self.running = True
            return 'queue'

    async def no_wait(delay):
        return None

    monkeypatch.setattr(core, 'visible_sleep', no_wait)
    assert asyncio.run(core.start_polling(Updater())) == 'queue'
    assert len(calls) == 3
