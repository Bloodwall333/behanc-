"""Offline contract tests for the Media Guard V5 mixed-gallery/DM upload update."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.link_gallery import extract_gallery
from bot.link_media import LinkMedia, MediaResult
from bot.private_upload import UploadInbox, validate_mp4_info, valid_upload_file


def test_album_discovers_mixed_media_in_markup_order():
    page = '''<main class="album">
    <figure><img data-src="https://public.example.org/images/one.jpg"></figure>
    <video data-video-src="https://public.example.org/clips/one.mp4"></video>
    <figure><a href="https://public.example.org/download/2" type="video/mp4">video</a></figure>
    <figure><img src="https://public.example.org/images/two.webp"></figure>
    </main>'''
    links, limited = extract_gallery(page, 'https://public.example.org/album', limit=10)
    assert not limited
    assert links == ['https://public.example.org/images/one.jpg',
                     'https://public.example.org/clips/one.mp4',
                     'https://public.example.org/download/2',
                     'https://public.example.org/images/two.webp']


def test_album_never_adds_unknown_redirect_or_private_scheme():
    page = '''<main class="gallery"><img src="javascript:alert(1)">
    <video src="http://public.example.org/movie.mp4"></video>
    <video src="https://public.example.org/movie.mp4"></video></main>'''
    items, _ = extract_gallery(page, 'https://public.example.org/', limit=10)
    assert items == ['https://public.example.org/movie.mp4']


def test_private_upload_grants_are_one_time_user_bound_and_expire():
    inbox = UploadInbox(ttl=900)
    token = inbox.create(100, -101)
    assert inbox.get(token, 200) is None
    assert inbox.get(token, 100).chat_id == -101
    assert inbox.consume(token, 200) is None
    assert inbox.consume(token, 100).chat_id == -101
    assert inbox.consume(token, 100) is None
    token = inbox.create(100, -101)
    inbox._pending[token] = inbox._pending[token].__class__(100, -101, 0)
    assert inbox.get(token, 100) is None


def test_upload_file_limits_extensions_and_path(tmp_path):
    root = tmp_path / 'data'
    candidate = root / 'screen_inbox_xyz' / 'uploaded.mp4'
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b'test')
    assert valid_upload_file(candidate, root)
    assert not valid_upload_file(tmp_path / 'secret.mp4', root)
    media = SimpleNamespace(file_size=200, file_name='clip.mp4', mime_type='video/mp4', file_unique_id='id')
    assert validate_mp4_info(media) == 200
    media.file_size = 22 * 1024 * 1024
    with pytest.raises(ValueError, match='20 MB'):
        validate_mp4_info(media)
    media.file_size = 200
    media.file_name = 'clip.zip'
    with pytest.raises(ValueError, match='mp4'):
        validate_mp4_info(media)


@pytest.mark.asyncio
async def test_screen_html_album_has_videos_not_photos(monkeypatch, tmp_path):
    from bot import link_media
    from contextlib import asynccontextmanager
    page = (b'<main class="gallery">'
            b'<video src="https://public.example.org/clip.mp4"></video>'
            b'<img src="https://public.example.org/still.jpg"></main>')
    visits = []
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
            visits.append(url)
            yield Reply()
    monkeypatch.setattr(link_media, 'public_client', lambda **kwargs: Client())
    async def validate(url): return None
    dl = LinkMedia(SimpleNamespace(web=SimpleNamespace(validate=validate)), mode='screen')
    async def resolve(url): return url, {'type':'text/html'}, 200
    dl.resolve = resolve
    async def retrieve(url, folder, notify, **kwargs):
        assert url.endswith('.mp4')
        folder.mkdir(exist_ok=True, parents=True)
        file = folder / 'clip.mp4'
        file.write_bytes(b'clip')
        return MediaResult(file, 'video', 'Video', url, 4)
    dl._retrieve = retrieve
    async def notify(*args, **kwargs): pass
    result = [item async for item in dl.screen_sources('https://public.example.org/gallery', tmp_path, notify)]
    assert [item.kind for item in result] == ['video']
    assert len(visits) == 1


@pytest.mark.asyncio
async def test_download_mixed_gallery_adds_video_outside_grid(monkeypatch, tmp_path):
    from bot import link_media
    from contextlib import asynccontextmanager
    page = (b'<div class="album"><figure><img src="https://public.example.org/a.jpg">'
            b'<img src="https://public.example.org/b.png"></figure></div>'
            b'<video src="https://public.example.org/c.mp4"></video>')
    class Reply:
        is_redirect = False
        status_code = 200
        headers = {'content-type':'text/html'}
        async def aiter_bytes(self, *args): yield page
    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        @asynccontextmanager
        async def stream(self, method, url, **kwargs): yield Reply()
    monkeypatch.setattr(link_media, 'public_client', lambda **kwargs: Client())
    async def validate(url): pass
    dl = LinkMedia(SimpleNamespace(web=SimpleNamespace(validate=validate)), mode='download')
    async def resolve(url, **kwargs):
        return url, {'type':'video/mp4' if url.endswith('.mp4') else 'image/jpeg'}, 200
    dl.resolve = resolve
    async def direct_image(url, folder, notify, **kwargs):
        f = folder / ('img' + ('.png' if url.endswith('.png') else '.jpg'))
        f.write_bytes(b'image')
        return MediaResult(f, 'photo', 'P', url, f.stat().st_size)
    async def direct_video(url, folder, notify, **kwargs):
        f = folder / 'video.mp4'
        f.write_bytes(b'video')
        return MediaResult(f, 'video', 'V', url, f.stat().st_size)
    dl._direct_image = direct_image
    dl._direct_video = direct_video
    async def notify(*args, **kwargs): pass
    batch = await dl._html_gallery('https://public.example.org/album', tmp_path, notify)
    assert [media.kind for media in batch.items] == ['photo', 'photo', 'video']


def test_stale_media_cleanup_removes_only_own_expired_folders(tmp_path):
    import os
    import time
    from bot.temp_cleanup import clean_orphaned_media
    root = tmp_path / 'data'
    root.mkdir()
    old = root / 'screen_inbox_deadbeef'
    old.mkdir()
    (old / 'uploaded.mp4').write_bytes(b'video')
    good = root / 'music_current1234'
    good.mkdir()
    (good / 'clip.mp3').write_bytes(b'audio')
    permanent = root / 'database'
    permanent.mkdir()
    (permanent / 'bot.db').write_bytes(b'123')
    now = time.time()
    os.utime(old, (now - 40000, now - 40000))
    os.utime(permanent, (now - 40000, now - 40000))
    result = clean_orphaned_media(root, now=now)
    assert result == {'deleted': 1, 'bytes_freed': 5}
    assert not old.exists()
    assert good.exists() and permanent.exists()


@pytest.mark.asyncio
async def test_compressed_rss_with_bounded_decoded_size():
    import gzip
    import httpx
    from bot.web import Web, SourceUnavailable
    def response(request):
        return httpx.Response(200, headers={'content-encoding': 'gzip'},
                              content=gzip.compress(b'<rss>ok</rss>'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        body, _, _ = await Web(client, resolve_hosts=False).bytes('https://example.org/feed', limit=80)
    assert body == b'<rss>ok</rss>'
