"""Offline tests: idle native rejuvenation and video-only liveness evidence."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from bot.video_health_v579 import VideoFlowGuard
from bot.voice_process import VoiceProcessDriver
from bot.screen import Screen


def sample(video=True, audio=True, count=0, accessible=True):
    return {'video_probe_supported': accessible,
            'ffmpeg_video_observed': video,
            'ffmpeg_audio_observed': audio,
            'ffmpeg_video_output_bytes': count}


def test_ffmpeg_video_io_failure_eventually_triggers_but_not_immediately():
    guard = VideoFlowGuard(start=0, grace=18, stall=24)
    assert guard.check(sample(count=100), now=10) is None
    assert guard.check(sample(count=100), now=18) is None
    for t in (21, 24, 30, 36, 39):
        assert guard.check(sample(count=100), now=t) is None
    assert guard.check(sample(count=100), now=43) == 'video_process_output_stalled'


def test_flow_progress_prevents_false_recovery_and_no_video_probes_disable_alarm():
    guard = VideoFlowGuard(start=0, grace=18, stall=24)
    for t in range(18, 150, 3):
        assert guard.check(sample(count=100*t), now=t) is None
    missing = VideoFlowGuard(start=0)
    for t in range(0, 300, 3):
        assert missing.check(sample(False, True, None, accessible=False), now=t) is None


def test_audio_only_with_missing_video_is_detected_after_sustained_absence():
    guard = VideoFlowGuard(start=0, grace=18, stall=24)
    for t in (0, 18, 21, 30, 39):
        assert guard.check(sample(False, True, None), now=t) is None
    assert guard.check(sample(False, True, None), now=42) == 'video_process_absent_audio_present'


def test_pause_and_near_end_never_count_as_stalls():
    guard = VideoFlowGuard(start=0, grace=18, stall=24)
    assert guard.check(sample(count=10), now=20) is None
    for t in (30, 40, 50, 60, 90):
        assert guard.check(sample(count=10), now=t, paused=True) is None
        assert guard.check(sample(count=10), now=t+1, remaining=15) is None
    assert guard.check(sample(count=10), now=98) is None


@pytest.mark.asyncio
async def test_idle_eight_hour_worker_recycled_only_for_video(monkeypatch, tmp_path):
    settings = SimpleNamespace(api_id=19, api_hash='dummy',
                               session_string='dummy_session', chat_id=-100111)
    driver = VoiceProcessDriver(settings, tmp_path, tmp_path)
    driver.worker_started_at = time.monotonic() - 8*3600
    calls = []

    class Pipe:
        def write(self, raw):
            packet = json.loads(raw)
            calls.append(packet['op'])
            result = {'kind':packet['op']} if packet['op'] in ('play_video','play_audio') else {}
            asyncio.get_running_loop().call_soon(driver._pending[packet['id']].set_result, result)
        async def drain(self): pass
    driver.proc = SimpleNamespace(pid=10, returncode=None, stdin=Pipe())

    async def start(): pass
    async def recycle(reason):
        calls.append('recycle:'+reason)
        driver.worker_started_at = time.monotonic()
    monkeypatch.setattr(driver, 'start', start)
    monkeypatch.setattr(driver, '_recycle_unlocked', recycle)

    await driver._rpc('play_audio', chat_id=-100111)
    await driver._rpc('play_video', chat_id=-100111)
    assert calls == ['play_audio', 'play_video']  # active audio is not interrupted
    await driver._rpc('silence', chat_id=-100111)
    await driver._rpc('play_video', chat_id=-100111)
    assert calls == ['play_audio', 'play_video', 'silence',
                     'recycle:stale_idle_video_generation', 'play_video']


@pytest.mark.asyncio
async def test_idempotent_join_does_not_mark_active_video_as_idle(monkeypatch, tmp_path):
    settings = SimpleNamespace(api_id=19, api_hash='dummy',
                               session_string='dummy_session', chat_id=-100111)
    driver = VoiceProcessDriver(settings, tmp_path, tmp_path)
    driver.worker_started_at = time.monotonic() - 8*3600
    driver._media_kind = 'play_video'
    class Pipe:
        def write(self, raw):
            packet = json.loads(raw)
            asyncio.get_running_loop().call_soon(
                driver._pending[packet['id']].set_result, {'kind':'play_video'})
        async def drain(self): pass
    driver.proc = SimpleNamespace(pid=10, returncode=None, stdin=Pipe())
    async def start(): pass
    monkeypatch.setattr(driver,'start',start)
    assert (await driver._rpc('join',chat_id=-100111)) == {'kind':'play_video'}
    assert driver._media_kind == 'play_video'


@pytest.mark.asyncio
async def test_video_recovery_preserves_quality_fps_and_playback_offset(monkeypatch):
    events = []
    class Driver:
        stream_epoch = 8
        async def play_video(self, cid, path, profile='quality', start_seconds=0):
            events.append(('play', profile, round(start_seconds)))
        async def recycle_video(self, reason):
            events.append(('recycle', reason))
    service = SimpleNamespace(voice=SimpleNamespace(cfg=SimpleNamespace(chat_id=-1001), driver=Driver()))
    screen = Screen(service)
    screen._current_file = Path('/tmp/movie.mp4')
    screen._duration = 5000
    screen._item_limit = 5000
    screen._state = 'live'
    screen._offset = 400
    screen._started = time.monotonic() - 12
    async def no_edit(): pass
    monkeypatch.setattr(screen, '_edit_live', no_edit)
    await screen._regenerate_video('video_process_output_stalled')
    assert screen._play_profile == 'quality'
    assert events[0][0:2] == ('play','quality')
    assert 410 <= events[0][2] <= 415
    await screen._regenerate_video('video_process_absent_audio_present')
    assert events[1] == ('recycle','video_flow_regeneration')
    assert events[2][0:2] == ('play','quality')
    assert screen._recoveries == 2
    from bot.link_media import LinkMediaError
    with pytest.raises(LinkMediaError, match='bounded'):
        await screen._regenerate_video('still_lost')


def test_screen_defaults_do_not_enable_quality_fallback(monkeypatch):
    monkeypatch.delenv('SCREEN_ALLOW_QUALITY_FALLBACK', raising=False)
    screen = Screen(SimpleNamespace())
    assert screen._allow_fallback is False
    assert screen._recovery_limit == 2


@pytest.mark.asyncio
async def test_screen_resume_rearms_guard_without_lowering_fps():
    class Driver:
        async def resume(self, cid): return None
    screen = Screen(SimpleNamespace(voice=SimpleNamespace(cfg=SimpleNamespace(chat_id=-1),
                                                           driver=Driver())))
    screen._state = 'live'
    screen._task = asyncio.create_task(asyncio.sleep(10))
    screen._current_file = Path('/tmp/clip.mp4')
    screen._paused = True
    screen._paused_since = time.monotonic() - 180
    screen._started = time.monotonic() - 190
    screen._video_guard = VideoFlowGuard(start=time.monotonic() - 800)
    try:
        assert await screen.resume() == 'SCREEN | RESUMED'
        assert screen._video_guard.started > time.monotonic() - 5
        assert screen._video_guard.check(sample(count=0)) is None
    finally:
        screen._task.cancel()
        await asyncio.gather(screen._task, return_exceptions=True)


def test_ffmpeg_pipe_flushing_keeps_exact_same_pixel_frames(tmp_path):
    import shlex
    import shutil
    import subprocess
    from bot.call_media import ffmpeg_commands
    if not shutil.which('ffmpeg'):
        pytest.skip('FFmpeg not present')
    movie = tmp_path / 'sample.mp4'
    subprocess.run(['ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-y',
                    '-f','lavfi','-i','testsrc2=size=160x90:rate=30',
                    '-t','0.25', '-c:v', 'mpeg4', str(movie)],
                   check=True, capture_output=True, timeout=20)
    _, shell_video = ffmpeg_commands(movie, (160, 90, 30))
    requested = shlex.split(shell_video)
    ix = requested.index('-flush_packets')
    assert requested[ix+1] == '1'
    original = requested[:ix] + requested[ix+2:]
    before = subprocess.run(original, check=True, capture_output=True, timeout=20).stdout
    after = subprocess.run(requested, check=True, capture_output=True, timeout=20).stdout
    assert before == after
    assert len(after) > 0 and len(after) % (160*90*3//2) == 0
