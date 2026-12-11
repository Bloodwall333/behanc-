"""Regression tests for live dashboard, measurable API ping and stream profiles."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.screen import Screen


def screen_with_fakes():
    """No credentials or Telegram connection required."""
    class FakeBot:
        async def get_me(self):
            await asyncio.sleep(.001)
            return {'id': 1}
    service = SimpleNamespace(bot=FakeBot(), voice=SimpleNamespace(connected=True))
    screen = Screen(service)
    return screen


def test_screen_profile_selection_and_live_status(monkeypatch):
    monkeypatch.setenv('SCREEN_OPTIMIZATION', 'auto')
    screen = screen_with_fakes()
    assert 'AUTO' in screen.profile_status()
    assert 'BALANCED' in screen.set_optimization('balanced')
    assert '480p' in screen.profile_status()
    assert 'STABLE' in screen.set_optimization('low')
    assert 'QUALITY' in screen.set_optimization('off')
    with pytest.raises(ValueError):
        screen.set_optimization('8k')
    screen._state = 'live'
    screen._title = 'Sample stream'
    screen._started = 100
    screen._duration = 100
    screen._active_profile = 'auto'
    screen._play_profile = 'quality'
    screen._rtt_ms = 52.7
    report = screen._live_text(elapsed=25)
    assert 'Progress: [###---------' in report
    assert '25%' in report
    assert '1m 15s' in report
    assert 'Telegram Bot API): 53 ms' in report
    assert 'Call connected: YES' in report


@pytest.mark.asyncio
async def test_api_ping_is_actually_measured():
    screen = screen_with_fakes()
    await screen._measure_rtt()
    assert screen._rtt_ms is not None
    assert 1 <= screen._rtt_ms < 4000


@pytest.mark.asyncio
async def test_auto_fallback_to_lower_resolution(monkeypatch):
    monkeypatch.setenv('SCREEN_ALLOW_QUALITY_FALLBACK', '1')
    screen = screen_with_fakes()
    events = []
    class Driver:
        async def play_video(self, chat_id, file, profile='quality'):
            events.append(profile)
            if profile == 'quality':
                raise RuntimeError('test simulated HD failure')
    screen.s.voice.cfg = SimpleNamespace(chat_id=-10023)
    screen.s.voice.driver = Driver()
    screen._active_profile = 'auto'
    await screen._play_with_profile(Path('/tmp/test.mp4'))
    assert events == ['quality', 'balanced']
    assert screen._play_profile == 'balanced'


@pytest.mark.asyncio
async def test_quality_does_not_retry():
    screen = screen_with_fakes()
    class Driver:
        async def play_video(self, chat_id, file, profile='quality'):
            raise RuntimeError('stream failed')
    screen.s.voice.cfg = SimpleNamespace(chat_id=-10023)
    screen.s.voice.driver = Driver()
    screen._active_profile = 'quality'
    with pytest.raises(RuntimeError):
        await screen._play_with_profile(Path('/tmp/test.mp4'))


@pytest.mark.asyncio
async def test_heartbeat_refreshes_message(monkeypatch):
    screen = screen_with_fakes()
    class Notice:
        def __init__(self): self.reports = []
        async def edit_text(self, value): self.reports.append(value)
    screen._notice = Notice()
    screen._state = 'live'
    screen._title = 'Demo'
    screen._started = __import__('time').monotonic()
    screen._duration = 50
    screen._active_profile = 'stable'
    screen._play_profile = 'stable'
    monkeypatch.setattr('bot.screen.HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr('bot.screen.PING_SECONDS', 0.015)
    await screen._monitor_live(.045)
    assert len(screen._notice.reports) >= 3
    assert all('SCREEN | LIVE' in item for item in screen._notice.reports)
    assert any('Ping (Telegram Bot API):' in item for item in screen._notice.reports)
