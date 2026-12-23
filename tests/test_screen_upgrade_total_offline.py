"""Regression coverage for generic HTTPS media and playlist error recovery.

All tests are offline. No Telegram or remote MEGA request is performed.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import shlex
import shutil
import subprocess
from types import SimpleNamespace

import httpx
import pytest

from bot.link_media import LinkMedia, LinkMediaError, ProgressNotice, media_failure, public_referer
from bot.link_gallery import extract_video_links
from bot.call_media import ffmpeg_commands, probe_media
from bot.screen import Screen


def test_ordinary_referer_does_not_expose_video_page_query_or_fragment():
    assert public_referer('https://media.example.org/show?v=secret#private-key') == 'https://media.example.org/'
    assert public_referer('http://127.0.0.1/private') is None
    assert public_referer('https://127.0.0.1/private') is None


def test_html_playlist_prefers_actual_video_elements_to_player_metadata():
    html = '''<meta property="og:video" content="https://example.org/player/abc">
    <video data-video-src="https://cdn.example.org/1.mp4"></video>
    <video><source data-src="https://cdn.example.org/2.webm" type="video/webm"></video>
    <a href="/3.mp4">third</a><img src="/photo.png">'''
    urls, truncated = extract_video_links(html, 'https://example.org/gallery', limit=10)
    assert urls == ['https://cdn.example.org/1.mp4', 'https://cdn.example.org/2.webm', 'https://example.org/3.mp4']
    assert not truncated


def test_http_error_diagnostics_omit_signed_url():
    request = httpx.Request('GET', 'https://cdn.example.org/a.mp4?sig=very-secret')
    resp = httpx.Response(403, request=request)
    error = httpx.HTTPStatusError('403 at https://cdn.example.org/a.mp4?sig=very-secret', request=request, response=resp)
    reason = media_failure(error)
    assert 'HTTP 403' in reason and 'secret' not in reason and 'cdn.example.org' not in reason
    assert '[public URL]' in media_failure(LinkMediaError('Cannot fetch https://example.org/abc?token=secret'))


@pytest.mark.asyncio
async def test_progress_notice_displays_item_reason_even_when_throttled():
    class Message:
        def __init__(self): self.edits=[]
        async def edit_text(self, text): self.edits.append(text)
    m=Message()
    progress=ProgressNotice(m,'SCREEN')
    progress.last_edit=1000000000000
    await progress({'stage':'item_skipped','item_index':9,'total_items':16,'reason':'HTTP 403 from the media host'})
    assert '9/16' in m.edits[-1] and 'HTTP 403' in m.edits[-1]


@pytest.mark.asyncio
async def test_local_silent_video_generates_finite_silent_pcm(tmp_path):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('FFmpeg absent')
    media = tmp_path/'video.mp4'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-y','-f','lavfi','-i',
                    'color=c=black:size=64x64:rate=15','-t','0.4','-c:v','mpeg4',str(media)],
                   check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
    duration = await Screen._validate_av(media)
    assert duration is not None and duration > 0
    probe = await probe_media(media)
    assert {s.get('codec_type') for s in probe.get('streams', [])} == {'video'}
    audio, video = ffmpeg_commands(media, (64,64,15), has_audio=False, duration=duration)
    assert '-f lavfi' in audio and 'anullsrc' in audio
    raw = subprocess.run(shlex.split(audio), check=True, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, timeout=15).stdout
    assert 0 < len(raw) <= 48000*2*2*1 and len(raw) % 4 == 0
    assert set(raw) == {0}
    assert video

@pytest.mark.asyncio
async def test_screen_all_sixteen_skipped_returns_actionable_summary(tmp_path):
    class Notice:
        def __init__(self): self.edits=[]
        async def edit_text(self, message, **kw): self.edits.append(message)
    class Voice:
        cfg = SimpleNamespace(ready=True, chat_id=-100123)
        connected = True
        driver = None
        async def _desired(self): return 'off', None
        async def set_mode(self, chat_id, mode): pass
    class Errors:
        async def record(self, *args): pass
    async def skipped(url, folder, notify):
        await notify({'stage':'collection','total_items':16})
        for ix in range(1,17):
            await notify({'stage':'item_skipped','item_index':ix,'total_items':16,
                          'reason':'HTTP 403 from the media host'})
        if False:
            yield None
    service = SimpleNamespace(voice=Voice(), music=SimpleNamespace(current=None, queue=[]),
        screen_links=SimpleNamespace(screen_sources=skipped, max_seconds=60),
        config=SimpleNamespace(data_dir=tmp_path), errors=Errors())
    screen = Screen(service)
    notice = Notice()
    await screen.start('https://example.org/gallery', notice)
    await screen._task
    assert 'failed' in notice.edits[-1]
    assert not list(tmp_path.glob('screen_*'))
