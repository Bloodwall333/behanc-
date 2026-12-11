"""Offline regression fixtures for isolated, public HTML5 media galleries.

No real remote hosts or user content are contacted by these tests.
"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, mock

from bot.link_gallery import discover_gallery, extract_gallery, extract_video_links
from bot.link_media import LinkMedia, LinkMediaError, MediaBatch, MediaResult, album_like_url

BASE = 'https://public.example.test/a/current'
PHOTO = 'https://cdn.example.test/full-1.jpg'
VIDEO = 'https://cdn.example.test/video-2.mp4'
WRONG = 'https://cdn.example.test/unrelated-video.mp4'


class ScopeTests(TestCase):
    def test_explicit_gallery_excludes_related_and_footer(self):
        html = (f'<main><section class="gallery"><img data-original="{PHOTO}" src="/tiny.jpg">'
                f'<video src="{VIDEO}"></video></section>'
                f'<section class="related-gallery"><video src="{WRONG}"></video></section>'
                f'<footer><video src="https://cdn.example.test/footer.mp4"></video></footer></main>')
        obj = discover_gallery(html, BASE)
        self.assertEqual(obj.status, 'ok')
        self.assertEqual(obj.sources, (PHOTO, VIDEO))
        self.assertEqual(obj.video_sources, (VIDEO,))
        self.assertEqual(extract_video_links(html, BASE)[0], [VIDEO])

    def test_different_album_anchor_and_thumbnail_are_excluded(self):
        html = (f'<main class="gallery"><a href="https://public.example.test/a/another">'
                f'<img src="{WRONG}"></a><img src="{PHOTO}"></main>')
        self.assertEqual(extract_gallery(html, BASE)[0], [PHOTO])

    def test_two_disjoint_galleries_fail_closed(self):
        html = (f'<main><div class="gallery"><img src="{PHOTO}"></div>'
                f'<section class="album"><video src="{WRONG}"></video></section></main>')
        obj = discover_gallery(html, BASE)
        self.assertEqual(obj.status, 'ambiguous')
        self.assertEqual(obj.sources, ())

    def test_nested_album_scope_is_one_collection(self):
        html = (f'<main class="album"><section class="gallery"><img src="{PHOTO}">'
                f'<video src="{VIDEO}"></video></section></main>')
        self.assertEqual(discover_gallery(html, BASE).sources, (PHOTO, VIDEO))

    def test_direct_image_anchor_wins_over_thumbnail(self):
        html = (f'<main class="gallery"><a href="{PHOTO}"><img src="/thumb.jpg"></a>'
                f'<video src="{VIDEO}"></video></main>')
        self.assertEqual(discover_gallery(html, BASE).sources, (PHOTO, VIDEO))

    def test_srcset_and_original_prioritized(self):
        html = ('<main class="album"><img data-original="https://cdn.example.test/original.jpg" '
                'data-src="https://cdn.example.test/thumb.jpg" srcset="/medium.jpg 500w, /large.jpg 1500w">'
                f'<img srcset="/small.jpg 300w, {PHOTO} 1800w"></main>')
        self.assertEqual(discover_gallery(html, BASE).sources,
                         ('https://cdn.example.test/original.jpg', PHOTO))

    def test_video_source_without_extension_keeps_video_identity(self):
        html = ('<main class="gallery"><video><source type="video/mp4" '
                'src="https://cdn.example.test/media?id=xyz"></video></main>')
        obj = discover_gallery(html, BASE)
        self.assertEqual(obj.video_sources, ('https://cdn.example.test/media?id=xyz',))
        self.assertEqual(extract_video_links(html, BASE)[0], list(obj.video_sources))

    def test_gallery_can_have_exactly_one_entry(self):
        self.assertEqual(discover_gallery(f'<main class="gallery"><img src="{PHOTO}"></main>', BASE).sources,
                         (PHOTO,))

    def test_public_video_page_without_gallery_uses_safe_fallback(self):
        self.assertEqual(discover_gallery('<main><h1>Watch</h1></main>', BASE).status, 'none')

    def test_unresolved_video_marks_partial(self):
        obj = discover_gallery(f'<main class="album"><img src="{PHOTO}"><video poster="/poster.jpg"></video></main>', BASE)
        self.assertEqual(obj.sources, (PHOTO,))
        self.assertTrue(obj.truncated)

    def test_missing_gallery_media_is_explicit_empty(self):
        self.assertEqual(discover_gallery('<main class="gallery">No public media</main>', BASE).status, 'empty')

    def test_no_gallery_no_main_does_not_use_entire_page(self):
        self.assertEqual(discover_gallery(f'<video src="{WRONG}"></video>', BASE).status, 'none')

    def test_multiple_main_regions_are_ambiguous(self):
        html = f'<main><img src="{PHOTO}"></main><main><video src="{WRONG}"></video></main>'
        self.assertEqual(discover_gallery(html, BASE).status, 'ambiguous')

    def test_main_skips_related_content(self):
        html = (f'<main><figure><img src="{PHOTO}"></figure>'
                f'<div class="recommended"><video src="{WRONG}"></video></div></main>')
        self.assertEqual(discover_gallery(html, BASE).sources, (PHOTO,))

    def test_limits_keep_document_order(self):
        html = '<main class="gallery">' + ''.join(
            f'<img src="https://cdn.example.test/{n}.jpg">' for n in range(8)) + '</main>'
        obj = discover_gallery(html, BASE, limit=3)
        self.assertEqual(len(obj.sources), 3)
        self.assertTrue(obj.truncated)
        self.assertEqual(obj.sources[0], 'https://cdn.example.test/0.jpg')

    def test_album_path_classifier(self):
        self.assertTrue(album_like_url(BASE))
        self.assertTrue(album_like_url('https://site.test/albums/item-id'))
        self.assertFalse(album_like_url('https://site.test/watch?v=123'))
        self.assertFalse(album_like_url('https://site.test/index.html'))


class FakeResponse:
    def __init__(self, html, *, status=200):
        self.body = html.encode('utf-8')
        self.status_code = status
        self.is_redirect = False
        self.headers = {'content-type': 'text/html'}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aiter_bytes(self, size):
        yield self.body


class FakeClient:
    def __init__(self, html, *, status=200):
        self.html, self.status = html, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def stream(self, method, url):
        return FakeResponse(self.html, status=self.status)


class DownloadTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def validate(url):
            return None
        self.svc = SimpleNamespace(web=SimpleNamespace(validate=validate))
        self.downloader = LinkMedia(self.svc, max_mb=10)
        self.progress = []

    async def notify(self, event):
        self.progress.append(event)

    async def _run_html(self, html, *, status=200):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            async def resolve(url, referer=None):
                return url, {'type': 'video/mp4' if url.endswith('.mp4') else 'image/jpeg'}, 200
            async def image(url, output, notify, referer=None):
                from PIL import Image
                dest = output / 'image.png'
                Image.new('RGB', (1080, 1080)).save(dest)
                return MediaResult(dest, 'photo', 'Original', url, dest.stat().st_size)
            async def video(url, output, notify, referer=None):
                dest = output / 'video.mp4'
                dest.write_bytes(b'video' * 250)
                return MediaResult(dest, 'video', 'Movie', url, dest.stat().st_size)
            with mock.patch('bot.link_media.public_client', lambda **kw: FakeClient(html, status=status)), \
                    mock.patch.object(self.downloader, 'resolve', side_effect=resolve), \
                    mock.patch.object(self.downloader, '_direct_image', side_effect=image), \
                    mock.patch.object(self.downloader, '_direct_video', side_effect=video):
                return await self.downloader._html_gallery(BASE, root, self.notify)

    async def test_gallery_download_does_not_fetch_unrelated_clips(self):
        html = (f'<main class="gallery"><img src="{PHOTO}"><video src="{VIDEO}"></video></main>'
                f'<aside class="related"><video src="{WRONG}"></video></aside>')
        result = await self._run_html(html)
        self.assertIsInstance(result, MediaBatch)
        self.assertEqual([item.source for item in result.items], [PHOTO, VIDEO])
        self.assertFalse(result.truncated)

    async def test_single_item_does_not_fallback_to_other_extractor(self):
        result = await self._run_html(f'<main class="album"><img src="{PHOTO}"></main>')
        self.assertIsInstance(result, MediaBatch)
        self.assertEqual(len(result.items), 1)

    async def test_two_collections_raise(self):
        html = (f'<main><div class="gallery"><img src="{PHOTO}"></div>'
                f'<div class="album"><video src="{WRONG}"></video></div></main>')
        with self.assertRaisesRegex(LinkMediaError, 'Multiple galleries'):
            await self._run_html(html)

    async def test_album_without_identifiable_scope_refuses_fallback(self):
        with self.assertRaisesRegex(LinkMediaError, 'could not be isolated'):
            await self._run_html(f'<div><video src="{WRONG}"></video></div>')

    async def test_http_403_is_not_silently_retried_with_other_media(self):
        with self.assertRaisesRegex(LinkMediaError, 'HTTP 403'):
            await self._run_html('blocked', status=403)


if __name__ == '__main__':
    import unittest
    unittest.main()
