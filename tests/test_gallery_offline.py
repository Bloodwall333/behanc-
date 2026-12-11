"""No network/Telegram required: general-purpose gallery and screen routing."""
from pathlib import Path
from types import SimpleNamespace
import pytest

from bot.link_gallery import extract_gallery
from bot.link_media import LinkMedia, MediaBatch, MediaResult, ProgressNotice


def test_html_gallery_contains_unique_media_from_markup():
    html = '''<main><div class="photo-gallery"><img src="/a.jpg" width="600" height="400">
       <img data-src="https://cdn.example.org/b.png"><img src="/a.jpg">
       <video><source src="https://cdn.example.org/c.mp4"></video>
       <img src="/small.jpg" width="32" height="32"></div></main>'''
    links, truncated = extract_gallery(html, 'https://photos.example.org/album', limit=20)
    assert links == ['https://photos.example.org/a.jpg',
                     'https://cdn.example.org/b.png',
                     'https://cdn.example.org/c.mp4']
    assert not truncated
    assert extract_gallery(html, 'https://photos.example.org/album', limit=2)[1]


@pytest.mark.asyncio
async def test_html_gallery_routes_into_collection(tmp_path):
    service = SimpleNamespace(web=SimpleNamespace(validate=lambda url: None))
    media = LinkMedia(service)
    async def resolve(url):
        return url, {'type':'text/html', 'size':200}, 200
    async def gallery(url, folder, notify):
        paths = []
        for i in range(3):
            path = folder / f'{i}.jpg'
            path.write_bytes(b'1234')
            paths.append(MediaResult(path,'photo',f'Photo {i}',url,4))
        await notify({'stage':'collection', 'total_items':3})
        return MediaBatch(paths,url)
    media.resolve = resolve
    media._html_gallery = gallery
    async def should_not_run(*args):
        raise AssertionError('Video extractor should not be used for a gallery')
    media._extract_video = should_not_run
    events = []
    async def notify(event):
        events.append(event)
    batch = await media.retrieve('https://photos.example.org/a',tmp_path,notify)
    assert isinstance(batch, MediaBatch)
    assert len(batch.items)==3 and batch.size == 12
    assert events[-1]['stage']=='collection'


def test_album_upload_progress():
    notice = ProgressNotice(SimpleNamespace())
    assert '3/10' in notice.describe({'stage':'uploading', 'completed':3, 'total_items':10})
