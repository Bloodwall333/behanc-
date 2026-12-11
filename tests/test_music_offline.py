"""Offline, no-paid-API regression tests for the v4.2 music extension."""
import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.music_media import MusicMedia, MusicError, Track, filename_text, source_query
from bot.music import Music


def test_allowed_sources_and_rejected_urls():
    assert source_query('Daft Punk One More Time') == 'ytsearch1:Daft Punk One More Time'
    assert source_query('https://youtu.be/abc123') == 'https://youtu.be/abc123'
    assert source_query('https://soundcloud.com/test/song') == 'https://soundcloud.com/test/song'
    for value in ('', 'http://youtu.be/unsafe', 'https://youtube.com.evil.invalid/test',
                  'https://localhost/path', 'file:///etc/passwd', 'https://example.com/a',
                  'https://soundcloud.com@evil.invalid/track'):
        with pytest.raises(MusicError):
            source_query(value)
    assert '/' not in filename_text('bad/thing:track')


@pytest.mark.asyncio
async def test_lookup_and_duration_limit(monkeypatch):
    calls = []
    async def fake_cmd(args, **kwargs):
        calls.append(args)
        return json.dumps({'entries': [{'title': 'Test Song', 'uploader': 'Composer',
            'duration': 90, 'webpage_url': 'https://www.youtube.com/watch?v=valid',
            'thumbnail': 'https://i.ytimg.com/test.jpg'}]}).encode()
    monkeypatch.setattr('bot.music_media.command', fake_cmd)
    client = MusicMedia(SimpleNamespace(), max_duration=120)
    item = await client.lookup('Test Song', requester=100)
    assert (item.title, item.artist, item.duration, item.requester) == ('Test Song', 'Composer', 90, 100)
    assert calls[0][-1] == 'ytsearch1:Test Song'
    client.max_duration = 30
    with pytest.raises(MusicError): await client.lookup('Test Song')


@pytest.mark.asyncio
async def test_cover_tags_and_thumbnail(tmp_path):
    from PIL import Image
    from mutagen.id3 import ID3
    image = Image.new('RGB', (400, 250), '#344459')
    buffer = io.BytesIO()
    image.save(buffer, 'JPEG')
    class Web:
        async def bytes(self, url, limit=0):
            return buffer.getvalue(), {}, 200
    manager = MusicMedia(Web())
    item = Track('Song', 'Artist', 88, 'https://youtube.com/watch?v=ok',
                 'https://i.ytimg.com/image.jpg', 'YouTube')
    large, thumb = await manager.artwork(item, tmp_path)
    assert large.exists() and thumb.stat().st_size < 200_000
    mp3 = tmp_path / 'test.mp3'
    mp3.write_bytes(b'')
    manager.embed_tags(item, mp3, thumb)
    tags = ID3(mp3)
    assert tags.getall('APIC') and str(tags.getall('TIT2')[0]) == 'Song'


class Db:
    def __init__(self): self.prefs = {}
    async def ensure_group(self, cid): return {}
    async def query(self, sql, params, one=False):
        return {'limit_seconds': self.prefs[params[0]]} if params[0] in self.prefs else None
    async def execute(self, sql, params): self.prefs[params[0]] = params[1]

class Driver:
    def __init__(self): self.played = []; self.silences = 0
    def bind_stream_end(self, cb): self.cb = cb
    async def play_audio(self, cid, file): self.played.append((cid, file))
    async def silence(self, cid): self.silences += 1
    async def pause(self, cid): return None
    async def resume(self, cid): return None
    async def volume(self, cid, vol): return None

class Voice:
    def __init__(self):
        self.cfg = SimpleNamespace(chat_id=-1001234567890, ready=True)
        self.connected = True
        self.driver = Driver()
        self.mode = 'auto'
        self.modes = []
        self.joined_at = 0
    async def _desired(self): return self.mode, None
    async def set_mode(self, cid, new_mode):
        self.mode = 'manual' if new_mode == 'join' else new_mode
        self.modes.append(new_mode)
    def clock(self): return 1234

class Media:
    async def lookup(self, query, requester=0):
        return Track(query, 'Test artist', 8, 'https://youtube.com/watch?v=one', '', 'YouTube', requester)
    async def download(self, track, folder):
        path = folder / 'track.mp3'; path.write_bytes(b'fake'); return path
    async def artwork(self, track, folder):
        return None, None

class Bot:
    def __init__(self): self.messages=[]
    async def send_message(self, cid, text, **kwargs): self.messages.append(text)

class Errors:
    async def record(self, *args): return 'ref'


@pytest.mark.asyncio
async def test_music_queue_play_pause_resume_and_restore(tmp_path):
    voice = Voice()
    s = SimpleNamespace(voice=voice, web=None, config=SimpleNamespace(data_dir=tmp_path),
                        bot=Bot(), db=Db(), errors=Errors())
    music = Music(s, media=Media())
    runner = asyncio.create_task(music.run())
    try:
        track, position = await music.enqueue('Test playback', 31, voice.cfg.chat_id)
        assert position == 1
        for _ in range(50):
            if music.state == 'playing': break
            await asyncio.sleep(.05)
        assert music.state == 'playing'
        assert len(voice.driver.played) == 1
        await music.pause(); assert music.state == 'paused'
        await music.resume(); assert music.state == 'playing'
        await music.stop()
        for _ in range(60):
            if music.current is None: break
            await asyncio.sleep(.05)
        assert music.current is None
        assert voice.mode == 'auto'
        assert voice.joined_at == 1234
        assert voice.driver.silences >= 1
        assert s.bot.messages  # now-playing notification
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)


@pytest.mark.asyncio
async def test_playtime_is_persistent(tmp_path):
    voice = Voice(); db = Db()
    s = SimpleNamespace(voice=voice, web=None, config=SimpleNamespace(data_dir=tmp_path),
                        bot=Bot(), db=db, errors=Errors())
    music = Music(s, media=Media())
    await music.set_limit(90)
    other = Music(s, media=Media())
    await other.load()
    assert other._limit == 90

@pytest.mark.asyncio
async def test_delivery_sends_large_cover_then_telegram_audio(tmp_path):
    from PIL import Image
    class MockMedia(Media):
        max_bytes = 45 * 1024 * 1024
        async def artwork(self, track, folder):
            large = folder / 'cover.jpg'
            mini = folder / 'thumbnail.jpg'
            Image.new('RGB', (900, 900), 'navy').save(large, 'JPEG')
            Image.new('RGB', (320, 320), 'navy').save(mini, 'JPEG')
            return large, mini
        def embed_tags(self, track, path, thumb):
            # Avoid requiring a playable audio container from fake yt-dlp.
            pass
    class CapturingBot:
        def __init__(self): self.events = []
        async def send_photo(self, cid, photo, **kwargs):
            self.events.append(('photo', cid, bool(photo.read(2)), kwargs))
        async def send_audio(self, cid, audio, **kwargs):
            self.events.append(('audio', cid, bool(audio.read(2)), kwargs))
    bot = CapturingBot(); voice = Voice()
    s = SimpleNamespace(voice=voice, web=None, config=SimpleNamespace(data_dir=tmp_path),
                        bot=bot, db=Db(), errors=Errors())
    music = Music(s, media=MockMedia())
    await music.send_audio('Full Cover Song', 30, voice.cfg.chat_id)
    assert [x[0] for x in bot.events] == ['photo', 'audio']
    assert bot.events[1][3]['title'] == 'Full Cover Song'
    assert bot.events[1][3]['thumbnail'] is not None
    assert bot.events[1][3]['duration'] == 8


@pytest.mark.asyncio
async def test_queue_completes_without_skipping_next_track(tmp_path):
    voice = Voice()
    s = SimpleNamespace(voice=voice, web=None, config=SimpleNamespace(data_dir=tmp_path),
                        bot=Bot(), db=Db(), errors=Errors())
    music = Music(s, media=Media())
    runner = asyncio.create_task(music.run())
    try:
        await music.enqueue('Song A', 1, voice.cfg.chat_id)
        await music.enqueue('Song B', 2, voice.cfg.chat_id)
        for _ in range(50):
            if music.state == 'playing': break
            await asyncio.sleep(.05)
        assert music.current.title == 'Song A'
        await music.skip()
        for _ in range(60):
            if music.current and music.current.title == 'Song B' and music.state == 'playing': break
            await asyncio.sleep(.05)
        assert music.current.title == 'Song B'
        await music.stop()
        for _ in range(50):
            if not music.current: break
            await asyncio.sleep(.05)
        assert voice.mode == 'auto'
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
