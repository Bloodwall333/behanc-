import asyncio

import pytest

from bot import music_reliability_v577 as reliability


def test_link_lookup_keeps_the_callers_deadline_and_never_restarts(monkeypatch):
    seen = []

    class Proc:
        pid = 1
        returncode = None

        async def communicate(self):
            return b'', b''

    async def spawn(*args, **kwargs):
        return Proc()

    async def wait_for(awaitable, timeout):
        awaitable.close()
        seen.append(timeout)
        raise asyncio.TimeoutError

    monkeypatch.delenv('MG_MUSIC_METADATA_TIMEOUT', raising=False)
    monkeypatch.setattr(reliability.asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(reliability.asyncio, 'wait_for', wait_for)
    monkeypatch.setattr(reliability, '_kill', lambda proc: None)
    with pytest.raises(reliability.MusicProviderError):
        asyncio.run(reliability.reliable_command(
            ['--dump-single-json', '--', 'https://www.youtube.com/watch?v=Fv8N1k05SYY'], timeout=40))
    assert seen == [40]


def test_configured_track_limit_is_not_silently_cut_to_ten_minutes(monkeypatch):
    monkeypatch.setenv('MUSIC_MAX_DURATION_SECONDS', '1200')
    from bot.music_media import MusicMedia
    assert MusicMedia(None, max_duration=1200).max_duration == 1200
