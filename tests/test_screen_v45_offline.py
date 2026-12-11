"""Network-free regression tests for short YouTube URLs and fragment fallback."""
import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from bot.link_media import LinkMedia, MediaResult
from bot.link_worker import media_files, recoverable_error, run
from bot.screen import Screen


def test_fragments_are_retryable_only_when_transient(tmp_path):
    assert recoverable_error("[Errno 2] No such file or directory: 'video.part-Frag24'")
    assert recoverable_error('HTTP Error 503: Service unavailable')
    assert not recoverable_error('This video is private')
    assert not recoverable_error('Unsupported URL')
    (tmp_path / 'video.mp4').write_bytes(b'video')
    (tmp_path / 'video.mp4.part-Frag20').write_bytes(b'part')
    (tmp_path / 'image.jpg').write_bytes(b'image')
    assert len(media_files(tmp_path)) == 2
    assert len(media_files(tmp_path, single_video=True)) == 1


@pytest.mark.asyncio
async def test_youtube_short_url_skips_head_and_is_validated(monkeypatch):
    calls = []
    async def validate(url):
        calls.append(url)
    dl = LinkMedia(SimpleNamespace(web=SimpleNamespace(validate=validate)), mode='screen')
    async def fail(*a, **kw):
        raise AssertionError('No HEAD request should occur for short YouTube URLs')
    monkeypatch.setattr('httpx.AsyncClient', fail)
    url = 'https://youtu.be/bYK_1VznQPM?si=_pSrcsNOrScoGa67'
    returned_url, meta, status = await dl.resolve(url)
    assert returned_url == url and meta['type'] == 'text/html' and status == 200
    assert calls == [url]
    assert dl.max_bytes > LinkMedia(SimpleNamespace()).max_bytes


@pytest.mark.asyncio
async def test_screen_mode_skips_html_gallery(tmp_path):
    dl = LinkMedia(SimpleNamespace(web=None), mode='screen')
    async def resolve(url):
        return url, {'type': 'text/html'}, 200
    async def extract(url, folder, notify):
        file = folder / 'sample.mp4'
        file.write_bytes(b'video')
        return MediaResult(file, 'video', 'Sample', url, 5)
    async def gallery(*args):
        raise AssertionError('Do not download a whole photo gallery for a call')
    dl.resolve, dl._html_gallery, dl._extract_video = resolve, gallery, extract
    async def notify(_): pass
    result = await dl.retrieve('https://example.org/watch', tmp_path, notify)
    assert result.kind == 'video'


def test_worker_recovers_from_missing_fragment(monkeypatch, tmp_path, capsys):
    attempts = []
    class FakeYDL:
        def __init__(self, options):
            self.options = options
            attempts.append(options)
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def extract_info(self, url, download=True):
            if len(attempts) == 1:
                raise RuntimeError("Unable to download video: [Errno 2] No such file or directory: .part-Frag24")
            folder = Path(self.options['outtmpl']).parent
            folder.mkdir(parents=True, exist_ok=True)
            (folder / '001-demo.mp4').write_bytes(b'mocked-media')
            return {'id':'demo', 'title': 'Offline video', 'duration': 20}
    fake = ModuleType('yt_dlp')
    fake.YoutubeDL = FakeYDL
    fake_utils = ModuleType('yt_dlp.utils')
    fake_utils.DownloadError = RuntimeError
    monkeypatch.setitem(sys.modules, 'yt_dlp', fake)
    monkeypatch.setitem(sys.modules, 'yt_dlp.utils', fake_utils)
    monkeypatch.setattr(sys, 'argv', ['worker', '--url', 'https://example.org/video',
                                    '--output', str(tmp_path), '--max-bytes', '100000',
                                    '--max-seconds', '60', '--single-video'])
    run()
    events = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert [e['stage'] for e in events] == ['retry', 'result']
    assert Path(events[-1]['path']).exists()
    assert len(attempts) == 2
    assert attempts[0]['noplaylist'] and attempts[0]['playlistend'] == 1
    assert attempts[1]['concurrent_fragment_downloads'] == 1
    assert attempts[1]['hls_prefer_native'] is True
    assert not (tmp_path / 'attempt_1').exists()


@pytest.mark.asyncio
async def test_screen_uses_separate_downloader(tmp_path):
    class Voice:
        cfg = SimpleNamespace(ready=True, chat_id=-100234)
        connected = True
        driver = SimpleNamespace()
        joined_at = 0
        async def _desired(self): return 'auto', None
        async def set_mode(self, chat_id, mode): pass
        def clock(self): return 0
    class Notice:
        async def edit_text(self, text): pass
    class Errors:
        async def record(self, *args): pass
    class Bot:
        async def send_message(self, *args): pass
    events = []
    async def retrieve(url, folder, notice):
        events.append('screen_extractor')
        file = folder / 'video.mp4'
        file.write_bytes(b'dummy')
        return MediaResult(file, 'video', 'Test', url, 5, duration=30)
    async def not_called(*args):
        raise AssertionError('Do not use Bot API download limits for call video')
    async def play(chat, file):
        events.append('played')
    async def silence(chat):
        events.append('silenced')
    voice = Voice()
    voice.driver.play_video = play
    voice.driver.silence = silence
    service = SimpleNamespace(
        voice=voice,
        music=SimpleNamespace(current=None, queue=[]),
        config=SimpleNamespace(data_dir=tmp_path),
        links=SimpleNamespace(retrieve=not_called, max_seconds=5),
        screen_links=SimpleNamespace(retrieve=retrieve, max_seconds=120),
        bot=Bot(), errors=Errors())
    screen = Screen(service)
    async def validate(_): pass
    screen._validate_av = validate
    await screen.start('https://example.org/watch', Notice())
    for _ in range(100):
        if 'played' in events: break
        await asyncio.sleep(.005)
    assert 'screen_extractor' in events and 'played' in events
    assert await screen.stop()
    assert 'silenced' in events
