"""Offline regression tests for bounded photo broadcasting and in-call seeking."""
from __future__ import annotations

import asyncio
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.call_media import ffmpeg_commands, probe_media
from bot.link_media import MediaResult, LinkMediaError
from bot.screen_media import render_photo_clip, parse_timestamp, photo_duration
from bot.screen import Screen


def test_seek_parser_and_photo_limits():
    assert parse_timestamp('90') == 90
    assert parse_timestamp('01:30') == 90
    assert parse_timestamp('01:02:03') == 3723
    assert photo_duration('60') == 60
    for value in ('1:99', 'bad', '-5', '99:70', '25:00:00'):
        with pytest.raises(ValueError):
            parse_timestamp(value)
    for value in ('4', '301', '-5', 'abc'):
        with pytest.raises(ValueError):
            photo_duration(value)


def test_ffmpeg_seek_uses_local_offset_and_finite_silence():
    sound, video = ffmpeg_commands('/tmp/movie.mp4', (320, 240, 20),
        has_audio=False, duration=40, start_seconds=12)
    assert shlex.split(sound).index('-ss') < shlex.split(sound).index('-i')
    assert shlex.split(video).index('-ss') < shlex.split(video).index('-i')
    assert '-t 28.0' in sound
    with pytest.raises(ValueError):
        ffmpeg_commands('/tmp/movie.mp4', (320, 240, 20),
                        has_audio=False, duration=40, start_seconds=40)


@pytest.mark.asyncio
async def test_photo_conversion_produces_finite_video_and_removes_temporary(tmp_path):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('FFmpeg unavailable')
    from PIL import Image
    source = tmp_path / 'photo.png'
    Image.new('RGB', (240, 180), 'red').save(source)
    output = tmp_path / 'photo.mp4'
    await render_photo_clip(source, output, 5)
    media = await probe_media(output)
    assert any(stream['codec_type'] == 'video' for stream in media['streams'])
    assert not any(stream['codec_type'] == 'audio' for stream in media['streams'])
    assert 4 <= float(media['format']['duration']) <= 6
    cmd, _ = ffmpeg_commands(output, (240, 180, 10), has_audio=False,
                             duration=5, start_seconds=3)
    result = subprocess.run(shlex.split(cmd), capture_output=True, timeout=15)
    assert result.returncode == 0 and result.stdout and set(result.stdout) == {0}


@pytest.mark.asyncio
async def test_screen_controls_seek_pause_next_and_clean(tmp_path):
    events = []
    class Voice:
        cfg = SimpleNamespace(ready=True, chat_id=-100123)
        connected = True
        async def _desired(self): return 'off', None
        async def set_mode(self, cid, mode): events.append(('mode', mode))
        def clock(self): return time.monotonic()
    class Driver:
        stream_epoch = 0
        alive = True
        async def play_video(self, cid, file, profile='quality', start_seconds=0):
            events.append(('play', round(start_seconds, 1)))
        async def silence(self, cid): events.append(('silence',))
        async def pause(self, cid): events.append(('pause',))
        async def resume(self, cid): events.append(('resume',))
    class Notice:
        edits = []
        async def edit_text(self, value, **kw): self.edits.append(value)
    class Errors:
        async def record(self, *args): events.append(('error',))
    async def sources(url, folder, notify):
        part = folder/'item_001'
        part.mkdir()
        movie = part/'movie.mp4'
        movie.write_bytes(b'fake downloaded media')
        yield MediaResult(movie, 'video', 'A', url, movie.stat().st_size, duration=60)
        assert not part.exists(), 'Previous item not cleaned before next source'
    voice = Voice()
    voice.driver = Driver()
    service = SimpleNamespace(voice=voice, music=SimpleNamespace(current=None, queue=[]),
        screen_links=SimpleNamespace(screen_sources=sources, max_seconds=90),
        config=SimpleNamespace(data_dir=tmp_path), errors=Errors(), bot=SimpleNamespace())
    screen = Screen(service)
    async def valid(path): return 60
    screen._validate_av = valid
    notice = Notice()
    await screen.start('https://example.org/a.mp4', notice)
    async def wait_live():
        for _ in range(100):
            if screen._state == 'live':
                return
            await asyncio.sleep(.01)
        raise AssertionError('stream not live')
    await wait_live()
    assert 'SEEK REQUESTED' in screen.move(10)
    for _ in range(100):
        if ('play', 10.0) in events:
            break
        await asyncio.sleep(.01)
    assert ('play', 10.0) in events
    await screen.pause()
    paused = screen.position()
    await asyncio.sleep(.03)
    assert abs(screen.position() - paused) < .05
    await screen.resume()
    assert 'SEEK REQUESTED' in screen.move(-5)
    for _ in range(100):
        if len([e for e in events if e[0] == 'play']) >= 3:
            break
        await asyncio.sleep(.01)
    assert len([e for e in events if e[0] == 'play']) >= 3
    screen.next_item()
    await asyncio.wait_for(screen._task, 5)
    assert not list(tmp_path.glob('screen_*'))
    assert ('pause',) in events and ('resume',) in events


@pytest.mark.asyncio
async def test_photo_item_converts_streams_and_cleans_original(tmp_path):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('FFmpeg unavailable')
    from PIL import Image
    events = []
    class Voice:
        cfg = SimpleNamespace(ready=True, chat_id=-100123)
        connected = True
        async def _desired(self): return 'off', None
        async def set_mode(self, *args): pass
    class Driver:
        alive = True
        async def play_video(self, cid, path, *args, **kwargs):
            assert Path(path).exists()
            assert Path(path).suffix == '.mp4'
            events.append('play_photo')
        async def silence(self, cid): events.append('silence')
    class Notice:
        edits = []
        async def edit_text(self, value, **kw): self.edits.append(value)
    class Errors:
        async def record(self, *args): events.append('error')
    async def sources(url, folder, notify):
        item = folder/'item_001'; item.mkdir()
        photo = item/'img.png'
        Image.new('RGB', (320,240), 'white').save(photo)
        yield MediaResult(photo, 'photo', 'Picture', url, photo.stat().st_size)
        assert not item.exists()
    voice = Voice(); voice.driver = Driver()
    service = SimpleNamespace(voice=voice, music=SimpleNamespace(current=None,queue=[]),
        screen_links=SimpleNamespace(screen_sources=sources, max_seconds=90),
        config=SimpleNamespace(data_dir=tmp_path), errors=Errors(), bot=SimpleNamespace())
    screen = Screen(service)
    async def monitor(*args): return None
    screen._monitor_live = monitor
    await screen.start('https://example.org/image.jpg', Notice(), photo_seconds=5)
    await asyncio.wait_for(screen._task, 30)
    assert 'play_photo' in events
    assert 'ended' in Notice.edits[-1]
    assert not list(tmp_path.glob('screen_*'))

@pytest.mark.asyncio
async def test_photo_binary_content_after_https_redirect(monkeypatch, tmp_path):
    from bot import link_media
    from contextlib import asynccontextmanager
    from PIL import Image
    import io
    stream = io.BytesIO()
    Image.new('RGB', (64, 64), 'green').save(stream, format='PNG')
    data = stream.getvalue()
    visited = []
    class Reply:
        def __init__(self, redirect=False):
            self.is_redirect = redirect
            self.headers = {'location':'https://cdn.example.org/photo', 'content-type':'application/octet-stream',
                            'content-length':str(len(data))}
        def raise_for_status(self): pass
        async def aiter_bytes(self, block): yield data
    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return None
        @asynccontextmanager
        async def stream(self, method, url):
            visited.append(url)
            yield Reply(redirect=url.endswith('/redirect'))
    monkeypatch.setattr(link_media, 'public_client', lambda **kwargs: Client())
    async def validate(url):
        assert url.startswith('https://')
    downloader = link_media.LinkMedia(SimpleNamespace(web=SimpleNamespace(validate=validate)), mode='screen')
    async def notify(event): pass
    photo = await downloader._direct_image('https://example.org/redirect', tmp_path, notify)
    assert photo.kind == 'photo' and photo.file.suffix == '.png'
    assert photo.file.read_bytes() == data
    assert visited == ['https://example.org/redirect', 'https://cdn.example.org/photo']


@pytest.mark.asyncio
async def test_html_gallery_reuses_bounded_page_for_videos_and_pictures(monkeypatch, tmp_path):
    from bot import link_media
    from contextlib import asynccontextmanager
    import httpx
    page = (b'<main class="gallery">'
            b'<video src="https://files.example.org/first.mp4"></video>'
            b'<img src="https://files.example.org/still.png" width="400" height="300">'
            b'</main>')
    counter = []
    class Reply:
        is_redirect = False
        status_code = 200
        headers = {'content-type':'text/html'}
        async def aiter_bytes(self, *args): yield page
    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            counter.append(url)
            yield Reply()
    monkeypatch.setattr(link_media, 'public_client', lambda **kwargs: Client())
    async def validate(url): pass
    dl = link_media.LinkMedia(SimpleNamespace(web=SimpleNamespace(validate=validate)), mode='screen')
    async def resolve(url): return url, {'type':'text/html'}, 200
    dl.resolve = resolve
    async def retrieve(url, folder, notify, **kwargs):
        photo = url.endswith('.png')
        target = folder / ('item.png' if photo else 'item.mp4')
        target.write_bytes(b'file')
        return MediaResult(target, 'photo' if photo else 'video', 'A', url, 4)
    dl._retrieve = retrieve
    async def notify(*args, **kwargs): pass
    files = []
    async for result in dl.screen_sources('https://example.org/gallery', tmp_path, notify):
        files.append(result.kind)
        result.file.unlink()
    # V5 behavior: HTML galleries show only videos in /screen.
    assert files == ['video']
    assert counter == ['https://example.org/gallery']  # Never fetch the HTML twice.


def test_handlers_expose_shared_screen_controls_without_group_admin_requirement():
    from pathlib import Path
    source = Path(__file__).resolve().parents[1].joinpath('bot', 'handlers.py').read_text()
    section = source.split('async def screen_command(', 1)[1].split('async def screen_callback(', 1)[0]
    assert 'self.s.require_admin' not in section
    assert "'screen_control'" in section and 'photo_only=is_photo' in section
    assert 'screen_panel' in source and 'CallbackQueryHandler(self.screen_callback' in source
