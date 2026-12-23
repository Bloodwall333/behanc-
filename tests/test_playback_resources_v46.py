import asyncio
from pathlib import Path
import shlex
from types import SimpleNamespace

import pytest

from bot.call_media import local_media, video_dimensions, ffmpeg_commands
from bot.call_media import probe_media
from bot.screen import Screen
from bot.voice_process import WorkerUnavailable
from bot.workload import MediaWorkload


def test_hd_resolution_aspect_ratio_and_frame_rate_are_preserved():
    probe = {'streams':[{'codec_type':'video','width':1280,'height':720,'avg_frame_rate':'30/1'}]}
    assert video_dimensions(probe) == (1280, 720, 30)
    portrait = {'streams':[{'codec_type':'video','width':720,'height':1280,'avg_frame_rate':'30/1'}]}
    assert video_dimensions(portrait) == (404, 720, 30)


def test_raw_pipeline_bounds_threads_and_disallows_remote_input_protocols():
    audio, video = ffmpeg_commands(Path('/tmp/file with spaces.mp4'), (1280,720,30))
    for command in (audio, video):
        args = shlex.split(command)
        assert args[args.index('-protocol_whitelist')+1] == 'file,pipe'
        assert args[args.index('-threads')+1] in ('1', '2')
        assert args[args.index('-i')+1] == '/tmp/file with spaces.mp4'
    assert '1280:720' in video and '-f rawvideo' in video


def test_symlink_escape_and_empty_call_media_are_rejected(tmp_path):
    root = tmp_path/'data'; root.mkdir()
    outside = tmp_path/'outside.mp4'; outside.write_bytes(b'media')
    link = root/'escape.mp4'; link.symlink_to(outside)
    with pytest.raises(ValueError): local_media(link, root)
    empty = root/'empty.mp4'; empty.touch()
    with pytest.raises(ValueError): local_media(empty, root)


@pytest.mark.asyncio
async def test_foreground_call_blocks_background_conversion_until_release():
    gate = MediaWorkload()
    converted = asyncio.Event()
    async def background():
        async with gate.hold():
            converted.set()
    async with gate.hold(foreground=True):
        task = asyncio.create_task(background())
        await asyncio.sleep(.03)
        assert gate.foreground and not converted.is_set()
    await task
    assert converted.is_set() and not gate.foreground


@pytest.mark.asyncio
async def test_auto_never_retries_native_crash_at_lower_quality(monkeypatch):
    monkeypatch.delenv('SCREEN_ALLOW_QUALITY_FALLBACK', raising=False)
    calls = []
    class Driver:
        async def play_video(self, cid, path, profile='quality'):
            calls.append(profile)
            raise WorkerUnavailable('native crash')
    screen = Screen(SimpleNamespace(config=SimpleNamespace(data_dir=Path("/tmp")), voice=SimpleNamespace(cfg=SimpleNamespace(chat_id=-1), driver=Driver())))
    with pytest.raises(WorkerUnavailable):
        await screen._play_with_profile(Path('/tmp/test.mp4'))
    assert calls == ['balanced']


@pytest.mark.asyncio
async def test_real_ffmpeg_produces_hd_raw_video_and_pcm_audio(tmp_path):
    import shutil
    import subprocess
    if not shutil.which('ffmpeg'):
        pytest.skip('FFmpeg not installed')
    source = tmp_path/'sample.mp4'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-y','-f','lavfi','-i',
        'testsrc2=size=1280x720:rate=30','-f','lavfi','-i','sine=frequency=1000:sample_rate=48000',
        '-t','0.2','-c:v','libx264','-threads','2','-preset','ultrafast','-c:a','aac',str(source)],
        check=True, capture_output=True, timeout=20)
    probe = await probe_media(source)
    dimensions = video_dimensions(probe)
    assert dimensions == (1280,720,30)
    audio, video = ffmpeg_commands(source, dimensions)
    raw_video = subprocess.run(shlex.split(video), check=True, capture_output=True, timeout=15).stdout
    raw_audio = subprocess.run(shlex.split(audio), check=True, capture_output=True, timeout=15).stdout
    assert len(raw_video) >= 1280*720*3//2
    assert len(raw_video) % (1280*720*3//2) == 0
    assert len(raw_audio) > 0 and len(raw_audio) % 4 == 0
