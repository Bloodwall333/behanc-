"""Offline regressions for video collections, safe direct downloads and MEGA adapter."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from bot.link_gallery import extract_video_links
from bot.link_media import LinkMedia, MediaResult, LinkMediaError
from bot.mega_media import MegaMedia, is_mega_url
from bot.screen import Screen


def test_html_video_parser_deduplicates_and_ignores_images():
    html = '''<main><img src="photo.jpg"><video src="a.mp4"></video>
      <video><source src="/b.webm" type="video/webm"></video>
      <a href="a.mp4">same</a><a href="c.mp4">third</a></main>'''
    urls, truncated = extract_video_links(html, 'https://media.example.org/show', limit=2)
    assert urls == ['https://media.example.org/a.mp4', 'https://media.example.org/b.webm']
    assert truncated


def test_mega_share_recognition_exact_host():
    assert is_mega_url('https://mega.nz/folder/ABCDEF#key')
    assert is_mega_url('https://mega.co.nz/file/ABCDEFG#key')
    assert not is_mega_url('https://mega.nz.evil.example/folder/ABCDEF#key')
    assert not is_mega_url('https://example.org/mega.nz/file/ABCDEF')


@pytest.mark.asyncio
async def test_mega_list_and_download_validate_result(monkeypatch, tmp_path):
    mega = MegaMedia(30, 4)
    calls = []
    async def fake_run(payload, timeout, notify=None):
        calls.append(payload['op'])
        if payload['op'] == 'list':
            return {'stage':'result','items':[
                {'index':0,'name':'01.mp4','size':10},
                {'index':1,'name':'02.webm','size':10}], 'truncated':False}
        path = Path(payload['folder']) / 'mega_001.mp4'
        path.write_bytes(b'0123456789')
        return {'path':str(path), 'title':'01.mp4'}
    monkeypatch.setattr(mega, '_run', fake_run)
    url = 'https://mega.nz/folder/ABCDEF#secret_test'
    items, truncated = await mega.list(url)
    assert len(items) == 2 and not truncated
    async def notify(event): pass
    result = await mega.download(url, 0, tmp_path, notify)
    assert result.kind == 'video' and result.size == 10
    assert calls == ['list','download']


@pytest.mark.asyncio
async def test_octet_stream_direct_video_download(monkeypatch, tmp_path):
    from bot import link_media as mod
    data = b'\0\0\0\x18ftypisom' + b'1234567890'
    class Response:
        is_redirect = False
        headers = {'content-type':'application/octet-stream', 'content-length':str(len(data))}
        def raise_for_status(self): pass
        async def aiter_bytes(self, _): yield data
    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *_): pass
        @asynccontextmanager
        async def stream(self, *_a, **_kw): yield Response()
    monkeypatch.setattr(mod, 'public_client', lambda **kw: Client())
    async def validate(_): pass
    service = SimpleNamespace(web=SimpleNamespace(validate=validate))
    dl = LinkMedia(service, mode='screen')
    events = []
    async def notify(e): events.append(e)
    item = await dl._direct_video('https://files.example.org/a.mp4', tmp_path, notify)
    assert item.file.read_bytes() == data and item.kind == 'video'
    assert events[-1]['downloaded'] == len(data)


@pytest.mark.asyncio
async def test_screen_plays_sequentially_and_cleans(tmp_path):
    events = []
    class Voice:
        cfg = SimpleNamespace(ready=True, chat_id=-10011)
        connected = True
        joined_at = 0
        async def _desired(self): return 'off', None
        async def set_mode(self, cid, mode): events.append('mode:'+mode)
        def clock(self): return 10
    class Driver:
        async def play_video(self, cid, file):
            events.append('play:'+file.name)
        async def silence(self, cid): events.append('silence')
    voice = Voice()
    voice.driver = Driver()
    class Notice:
        messages = []
        async def edit_text(self, msg): self.messages.append(msg)
    class ErrorStore:
        async def record(self, *args): events.append('error')
    last = []
    async def sources(url, folder, notify):
        for ix in range(2):
            if last:
                assert not last[-1].exists(), 'Previous file must be removed before next download'
            part = folder / f'item_{ix:03d}'
            part.mkdir()
            path = part / f'video_{ix}.mp4'
            path.write_bytes(b'fake')
            last.append(path)
            yield MediaResult(path,'video',f'Clip {ix}',url,4, duration=1)
    service = SimpleNamespace(voice=voice,
                              music=SimpleNamespace(current=None, queue=[]),
                              screen_links=SimpleNamespace(screen_sources=sources,max_seconds=120),
                              config=SimpleNamespace(data_dir=tmp_path),
                              errors=ErrorStore(), bot=SimpleNamespace())
    screen = Screen(service)
    async def valid_av(path): return 1
    async def monitor(seconds): pass
    screen._validate_av = valid_av
    screen._monitor_live = monitor
    notice = Notice()
    await screen.start('https://example.org/playlist', notice)
    await screen._task
    assert events.count('silence') == 2
    assert events.count('play:video_0.mp4') == 1
    assert events.count('play:video_1.mp4') == 1
    assert 'Videos played: 2' in notice.messages[-1]
    assert screen._state == 'idle'
    assert not list(tmp_path.glob('screen_*'))


@pytest.mark.asyncio
async def test_screen_sources_html_playlist_is_lazy(monkeypatch, tmp_path):
    dl = LinkMedia(SimpleNamespace(web=None), mode='screen')
    async def resolve(url):
        return url, {'type':'text/html'}, 200
    async def links(url):
        return ['https://example.org/01.mp4', 'https://example.org/02.mp4']
    downloaded = []
    async def retrieve(url, folder, notify, **kwargs):
        file = folder / 'video.mp4'
        file.write_bytes(b'fake')
        downloaded.append(url)
        return MediaResult(file, 'video', file.name, url, 4)
    dl.resolve = resolve
    dl._html_video_sources = links
    dl._retrieve = retrieve
    async def notify(event): pass
    stream = dl.screen_sources('https://example.org/page.html', tmp_path, notify)
    first = await anext(stream)
    assert len(downloaded) == 1 and first.title == 'video.mp4'
    second = await anext(stream)
    assert len(downloaded) == 2 and second.file != first.file
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


@pytest.mark.asyncio
async def test_screen_sources_public_mega_playlist_is_lazy(monkeypatch, tmp_path):
    dl = LinkMedia(SimpleNamespace(web=None), mode='screen')
    requests = []
    async def fake_list(self, url):
        requests.append('list')
        return ([{'index':0, 'size':4, 'name':'01.mp4'},
                 {'index':2, 'size':4, 'name':'02.mp4'}], False)
    async def fake_download(self, url, index, folder, notify):
        requests.append('download:'+str(index))
        file = folder / f'{index}.mp4'
        file.write_bytes(b'fake')
        return MediaResult(file,'video',file.name,url,4)
    monkeypatch.setattr(MegaMedia, 'list', fake_list)
    monkeypatch.setattr(MegaMedia, 'download', fake_download)
    async def notify(event): pass
    stream = dl.screen_sources('https://mega.nz/folder/ABCDEFG#test', tmp_path, notify)
    first = await anext(stream)
    assert requests == ['list','download:0']
    second = await anext(stream)
    assert requests == ['list','download:0','download:2']
    assert first.file != second.file
    with pytest.raises(StopAsyncIteration): await anext(stream)
