"""Standalone offline tests; works without Telegram, network or yt-dlp installed."""
from __future__ import annotations
import asyncio
import contextlib
import importlib
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bot import music_reliability_v577 as m


def run(coro):
    return asyncio.run(coro)


def tests():
    samples = {
        'ERROR: HTTP Error 403: Forbidden': 'HTTP_403',
        'ERROR: HTTP Error 429: Too Many Requests': 'RATE_LIMIT',
        'ERROR: HTTP Error 503: Service Unavailable': 'PROVIDER_5XX',
        'ERROR: Sign in to confirm you’re not a bot': 'BOT_CHALLENGE',
        'ERROR: This video is private': 'PRIVATE',
        'ERROR: This video is age-restricted': 'AGE_RESTRICTED',
        'ERROR: This video is not available in your country': 'REGION',
        'ERROR: This video is unavailable': 'UNAVAILABLE',
        'ERROR: Requested format is not available': 'FORMAT',
        'ERROR: ffmpeg not found. Please install or provide the path': 'FFMPEG_MISSING',
        'ERROR: No supported JavaScript runtime was found': 'JS_RUNTIME',
        'ERROR: Connection reset by peer': 'NETWORK',
        'ERROR: Unsupported URL': 'UNSUPPORTED',
        'ERROR: unknown problem': 'SOURCE_ERROR',
    }
    for value, expected in samples.items():
        actual = m.classify(value)
        assert actual.code == expected, (value,actual.code,expected)
        assert len(str(actual)) < 255
        assert not actual.retryable or expected in {'NETWORK','PROVIDER_5XX'}
    assert m.classify('ERROR: Requested format is not available').fallback_allowed
    assert not m.classify('ERROR: HTTP Error 403: Forbidden').fallback_allowed
    assert m.provider_for(['--', 'ytsearch1:abc']) == 'youtube'
    assert m.provider_for(['--', 'https://youtu.be/id']) == 'youtube'
    assert m.provider_for(['--', 'https://on.soundcloud.com/abc']) == 'soundcloud'
    assert m._safe_args(['--', 'https://soundcloud.com/u/song'], 'soundcloud') == ['--', 'https://soundcloud.com/u/song']
    with patch.object(m,'runtime_args',return_value=[]):
        assert '--no-warnings' not in m._safe_args(['--no-warnings','--','ytsearch1:test'], 'youtube')
    with patch.object(m,'runtime_args',return_value=['--js-runtimes','node']):
        args = m._safe_args(['--ignore-config','--','ytsearch1:test'], 'youtube')
        assert args[:3] == ['--ignore-config','--js-runtimes','node'] and args[-2:] == ['--','ytsearch1:test']

    class MockProc:
        next_results = []
        def __init__(self):
            self.pid=1
            self.returncode=1
        async def communicate(self):
            result = self.next_results.pop(0)
            self.returncode=result[0]
            return result[1],result[2]
    async def mock_spawn(*args, **kwargs):
        return MockProc()

    async def capture(func, *args, **kwargs):
        with patch.object(asyncio, 'create_subprocess_exec', side_effect=mock_spawn), \
             patch.object(m,'runtime_args',return_value=[]):
            return await func(*args, **kwargs)

    m._PROVIDER_COOLDOWNS.clear()
    MockProc.next_results=[(0,b'{"title":"Hi"}',b'')]
    result=run(capture(m.reliable_command,['--dump-single-json','--','ytsearch1:hello'],timeout=3))
    assert result==b'{"title":"Hi"}'

    MockProc.next_results=[(1,b'',b'HTTP Error 403: Forbidden')]
    try:
        run(capture(m.reliable_command,['--','https://youtube.com/watch?v=1'],timeout=3))
        raise AssertionError('403 did not raise')
    except m.MusicProviderError as exc:
        assert exc.code=='HTTP_403'
        assert not MockProc.next_results

    MockProc.next_results=[(1,b'',b'HTTP Error 429: Too Many Requests')]
    try:
        run(capture(m.reliable_command,['--','ytsearch1:foo'],timeout=3))
        raise AssertionError('429 did not raise')
    except m.MusicProviderError as exc:
        assert exc.code == 'RATE_LIMIT'
        assert m._PROVIDER_COOLDOWNS.get('youtube', 0) > 0
    try:
        run(capture(m.reliable_command,['--','ytsearch1:bar'],timeout=3))
        raise AssertionError('rate-limit cooldown ignored')
    except m.MusicProviderError as exc:
        assert exc.code == 'RATE_LIMIT'
    m._PROVIDER_COOLDOWNS.clear()

    MockProc.next_results=[(1,b'',b'HTTP Error 503: Service Unavailable'),(0,b'recovered',b'')]
    res=run(capture(m.reliable_command,['--','https://youtube.com/watch?v=2'],timeout=3))
    assert res==b'recovered'

    MockProc.next_results=[(1,b'',b'ERROR: age-restricted')]
    try:
        run(capture(m.reliable_command,['--','https://youtube.com/watch?v=3'],timeout=3))
        raise AssertionError('age restriction did not raise')
    except m.MusicProviderError as exc:
        assert exc.code == 'AGE_RESTRICTED'

    original = lambda *args,**kwargs: None
    class Music: pass
    namespace={'command': original, 'MusicError': ValueError, 'MusicMedia': Music}
    m.install(namespace)
    assert namespace['command'] is m.reliable_command
    m.install(namespace)
    assert namespace['command'] is m.reliable_command
    assert not os.getenv('MUSIC_AUTH_COOKIE_REQUIRED')
    print('V5.7.7 OFFLINE TESTS PASSED: classifiers, cooldown, retry, integration, safety.')


if __name__=='__main__':
    tests()
