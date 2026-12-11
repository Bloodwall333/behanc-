"""Offline regression tests for MediaGuard V5.7.8 page, search and fallback."""
from __future__ import annotations
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from bot.media_upgrade_v578 import page_candidates, select_music, install_music, install_screen
from bot.music_media import MusicError, MusicMedia


def run(coro):
    return asyncio.run(coro)


def test_pages():
    page='https://example.org/video/123'
    assert page_candidates('<video src="/a.mp4"></video>',page)==['https://example.org/a.mp4']
    assert page_candidates('<meta property="og:video" content="https://example.org/v.mp4">',page)==['https://example.org/v.mp4']
    assert page_candidates('<iframe src="https://www.youtube.com/embed/abc"></iframe>',page)==[
        'https://www.youtube.com/embed/abc']
    assert not page_candidates('<iframe src="https://ads.example.net/banner"></iframe>',page)
    assert not page_candidates('<img src="/poster.jpg"><meta property="og:image" content="https://example.org/og.jpg">',page)
    js='<script type="application/ld+json">'+json.dumps({'@graph':[{'@type':'VideoObject','contentUrl':'https://video.example.org/raw.mp4',
       'embedUrl':'https://www.youtube.com/embed/123'}]})+'</script>'
    assert page_candidates(js,page)==['https://video.example.org/raw.mp4','https://www.youtube.com/embed/123']
    assert not page_candidates('<video src="http://127.0.0.1/a.mp4"></video>',page)
    assert not page_candidates('<video src="https://127.0.0.1/a.mp4"></video>',page)
    assert not page_candidates('<video src="https://example.org:8443/a.mp4"></video>',page)
    assert not page_candidates('<video src="javascript:alert(1)"></video>',page)
    assert len(page_candidates('<video src="/a.mp4"></video>'*50,page,limit=6)) == 1


def test_music_rank():
    data={'entries':[{'title':'Completely different', 'duration':90,'webpage_url':'https://youtu.be/a'},
                     {'title':'MC Tropa - Oficial', 'duration':140,'webpage_url':'https://youtu.be/b'}]}
    track=select_music(data,'mc tropa',9,1200)
    assert track.title=='MC Tropa - Oficial' and track.requester==9
    assert select_music({'entries':[{'title':'Private', 'duration':90,'webpage_url':'http://localhost:1234'}]},
                        'song',1,600) is None
    assert select_music({'entries':[{'title':'Too long', 'duration':1500,'webpage_url':'https://youtu.be/x'}]},
                        'song',1,600) is None


def test_music_fallback():
    import bot.music_media as mm
    class Fake:
        max_duration=1000
        async def lookup(self, query, requester=0):
            if query.startswith('https://'):
                return ('direct',query)
            raise MusicError('No matching song was found.')
    namespace={'MusicMedia':Fake}
    install_music(namespace)
    install_music(namespace)
    assert Fake.lookup._v578
    calls=[]
    async def fake_command(args, **kwargs):
        calls.append(args[-1])
        return json.dumps({'entries':[{'webpage_url':'https://youtu.be/b','duration':180,
                          'title':'Mc Tropa Oficial'}]}).encode()
    with patch.object(mm,'command',fake_command):
        track=run(Fake().lookup('mc tropa',42))
        assert track.title=='Mc Tropa Oficial' and calls==['ytsearch3:mc tropa']
    assert run(Fake().lookup('https://youtu.be/b'))==('direct','https://youtu.be/b')
    assert calls==['ytsearch3:mc tropa']
    async def fake_empty(args, **kwargs):
        return b'{"entries":[]}'
    with patch.object(mm,'command',fake_empty):
        try: run(Fake().lookup('mc tropa'))
        except MusicError as exc: assert 'YouTube or SoundCloud' in str(exc)
        else: raise AssertionError('Missing music fallback error')
    class FailRate:
        async def lookup(self, query, requester=0):
            raise MusicError('Rate limit HTTP 429')
    install_music({'MusicMedia':FailRate})
    with patch.object(mm,'command',fake_command):
        try: run(FailRate().lookup('mc tropa'))
        except MusicError as exc: assert '429' in str(exc)
        else: raise AssertionError('Rate limited source was retried')


def test_screen():
    class FakeScreen:
        screen=True
        max_items=10
        max_bytes=100_000_000
        max_seconds=600
        max_total_bytes=100_000_000
        async def _html_video_sources(self,url):
            self._last_html_page=(url, '<iframe src="https://www.youtube.com/embed/xyz"></iframe>')
            return []
        async def screen_sources(self,url,folder,notify,*,fast=False):
            await self._html_video_sources(url)
            if False: yield None
        async def _extract_video(self,url,folder,notify):
            assert url=='https://example.org/watch?id=one'
            return SimpleNamespace(kind='video',title='Fallback',file=folder/'v.mp4')
    fake=FakeScreen()
    install_screen({'LinkMedia':FakeScreen})
    install_screen({'LinkMedia':FakeScreen})
    assert FakeScreen.screen_sources._v578
    assert run(fake._html_video_sources('https://example.org/watch?id=one')) == [
        'https://www.youtube.com/embed/xyz']
    async def gather():
        with TemporaryDirectory() as d:
            return [m async for m in fake.screen_sources('https://example.org/watch?id=one',Path(d),
                        lambda event:asyncio.sleep(0))]
    with patch.dict(os.environ,{'SCREEN_DIRECT_PROGRESSIVE':'0'}):
        result=run(gather())
    assert len(result)==1 and result[0].title=='Fallback'
    class Working(FakeScreen):
        async def screen_sources(self,url,folder,notify,*,fast=False):
            yield SimpleNamespace(kind='video',title='Original',file=folder/'x.mp4')
    install_screen({'LinkMedia':Working})
    assert len(run(asyncio.sleep(0,result=None) if False else _working(Working())))==1


async def _working(working):
    with TemporaryDirectory() as d:
        return [x async for x in working.screen_sources('https://example.org/watch',Path(d),
                                                          lambda e:asyncio.sleep(0))]



def test_direct_mp4_buffering():
    from bot.call_media import video_dimensions
    assert video_dimensions({'streams':[{'codec_type':'video','width':1920,'height':1080,
        'avg_frame_rate':'60/1'}]},'quality')==(1280,720,30)
    import bot.progressive as prog
    import bot.call_media as cm
    class FakeMp4:
        screen=True
        max_items=1
        max_bytes=100_000_000
        max_seconds=600
        max_total_bytes=100_000_000
        s=SimpleNamespace(config=SimpleNamespace(data_dir=Path('/tmp')))
        async def _html_video_sources(self,url): return []
        async def resolve(self,url): return url,{'type':'video/mp4','size':20_000_000},200
        async def screen_sources(self,url,folder,notify,*,fast=False):
            yield SimpleNamespace(kind='video',title='Original downloader',file=folder/'movie.mp4')
    install_screen({'LinkMedia':FakeMp4})
    records=[]
    class FakeSession:
        def __init__(self, root, folder, offer, *, max_bytes, notify):
            self.offer=offer
            self.file=folder/'progressive.mp4'
            self.url='http://127.0.0.1:8000/token'
            self.size=7_000_000
            self._closed=False
            records.append(self)
        async def start(self): return self
        async def wait_ready(self,**kwargs): return True
        async def close(self): self._closed=True
    async def metadata(path):
        return {'streams':[{'codec_type':'video'}], 'format':{'duration':'90.0'}}
    with TemporaryDirectory() as folder:
        with patch.object(prog,'ProgressiveSession',FakeSession),patch.object(cm,'probe_media',metadata), \
             patch.dict(os.environ,{'SCREEN_DIRECT_PROGRESSIVE':'1'}):
            result=run(_stream(FakeMp4(),'https://example.org/movie.mp4',Path(folder)))
    assert len(result)==1 and result[0].progressive and result[0].duration==90
    assert len(records)==1 and not records[0]._closed
    records[0]._closed=True # Screen closes after playback; no network touched here.


async def _stream(obj,url,folder):
    return [x async for x in obj.screen_sources(url,folder,lambda e:asyncio.sleep(0))]

if __name__ == '__main__':
    test_pages(); test_music_rank(); test_music_fallback(); test_screen(); test_direct_mp4_buffering()
    print('V5.7.8 OFFLINE TESTS PASSED: page video metadata, iframe, SSRF rejection, music search, fallback, idempotency')
