"""Offline R5 gallery scoping regressions. No remote requests or content."""
import unittest
from bot.link_gallery import discover_gallery

BASE = 'https://www.example.test/a/gallery-one'
CDN = 'https://cdn.example.test'


def link(index, ext='mp4'):
    return f'{CDN}/original/{index:02d}.{ext}'


class GalleryScopingR5(unittest.TestCase):
    def test_repeated_one_media_tiles_in_one_main_collection(self):
        snippets = ''.join(f'<div class="gallery"><video src="{link(i)}"></video></div>'
                           for i in range(10))
        html = '<main><h1>Current collection</h1><div class="content">' + snippets + '</div></main>'
        r = discover_gallery(html, BASE)
        self.assertEqual(r.status, 'ok')
        self.assertEqual(r.sources, tuple(link(i) for i in range(10)))
        self.assertEqual(r.video_sources, r.sources)

    def test_mixed_original_photos_and_videos_keep_order(self):
        html = ('<main><div class="collection-tiles">'
                f'<div class="gallery"><img src="/thumb.jpg" data-original="{link(1, "jpg")}"></div>'
                f'<div class="gallery"><video src="{link(2)}"></video></div>'
                f'<div class="gallery"><img srcset="/tiny.jpg 200w, {link(3, "png")} 1600w"></div>'
                '</div></main>')
        r = discover_gallery(html, BASE)
        self.assertEqual(r.status, 'ok')
        self.assertEqual(r.sources, (link(1, 'jpg'), link(2), link(3, 'png')))
        self.assertEqual(r.video_sources, (link(2),))

    def test_off_main_unlabeled_gallery_not_included(self):
        html = (f'<main><section class="gallery"><video src="{link(1)}"></video></section></main>'
                f'<section class="gallery"><video src="{link(99)}"></video></section>')
        self.assertEqual(discover_gallery(html, BASE).sources, (link(1),))

    def test_empty_decorative_gallery_does_not_cause_ambiguity(self):
        html = (f'<main><section class="gallery">&nbsp;</section>'
                f'<section class="album"><img src="{link(1,"jpg")}"></section></main>')
        r = discover_gallery(html, BASE)
        self.assertEqual(r.status, 'ok')
        self.assertEqual(r.sources, (link(1, 'jpg'),))

    def test_different_nonempty_collections_remain_ambiguous(self):
        html = (f'<main><section class="gallery"><img src="{link(1,"jpg")}"></section>'
                f'<div class="album"><video src="{link(2)}"></video></div></main>')
        self.assertEqual(discover_gallery(html, BASE).status, 'ambiguous')

    def test_independent_multi_item_collections_remain_ambiguous(self):
        html = ('<main>' +
                '<div class="gallery">' + ''.join(f'<img src="{link(i,"jpg")}">' for i in (1,2)) + '</div>' +
                '<div class="gallery">' + ''.join(f'<img src="{link(i,"jpg")}">' for i in (3,4)) + '</div>' +
                '</main>')
        self.assertEqual(discover_gallery(html, BASE).status, 'ambiguous')

    def test_different_explicit_ids_not_combined(self):
        html = (f'<main><div data-gallery-id="x" class="gallery"><video src="{link(1)}"></video></div>'
                f'<div data-gallery-id="y" class="gallery"><video src="{link(2)}"></video></div></main>')
        self.assertEqual(discover_gallery(html, BASE).status, 'ambiguous')

    def test_shared_explicit_collection_id_combined(self):
        html = (f'<main><section><div data-album-id="same" class="gallery"><video src="{link(1)}"></video></div></section>'
                f'<section><div data-album-id="same" class="gallery"><img src="{link(2,"jpg")}"></div></section></main>')
        r = discover_gallery(html, BASE)
        self.assertEqual(r.status, 'ok')
        self.assertEqual(r.sources, (link(1),link(2,'jpg')))

    def test_explicit_video_data_file_is_scoped(self):
        html = (f'<main><div class="gallery"><video data-file="{link(1)}"></video></div></main>'
                f'<aside class="related"><video data-file="{link(2)}"></video></aside>')
        r = discover_gallery(html, BASE)
        self.assertEqual(r.video_sources, (link(1),))
        self.assertEqual(r.sources, (link(1),))

    def test_embed_without_direct_file_stays_unresolved(self):
        html = '<main><div class="gallery"><iframe src="https://player.example.test/embed/88"></iframe></div></main>'
        r = discover_gallery(html, BASE)
        self.assertEqual(r.status, 'empty')
        self.assertEqual(r.video_sources, ())

    def test_unresolved_video_placeholder_marks_partial(self):
        html = (f'<main><div class="content"><div class="gallery"><video poster="/tiny.jpg"></video></div>'
                f'<div class="gallery"><img src="{link(1,"jpg")}"></div></div></main>')
        r = discover_gallery(html, BASE)
        self.assertEqual(r.status, 'ok')
        self.assertEqual(r.sources, (link(1, 'jpg'),))
        self.assertTrue(r.truncated)

    def test_repeated_tiles_with_limit_and_order(self):
        html = '<main>' + ''.join(f'<section class="album"><video src="{link(i)}"></video></section>' for i in range(12)) + '</main>'
        r = discover_gallery(html, BASE, limit=4)
        self.assertEqual(r.status, 'ok')
        self.assertEqual(r.sources, tuple(link(i) for i in range(4)))
        self.assertTrue(r.truncated)

    def test_two_separate_main_areas_are_ambiguous(self):
        html = f'<main><video src="{link(1)}"></video></main><main><video src="{link(2)}"></video></main>'
        self.assertEqual(discover_gallery(html, BASE).status, 'ambiguous')

    def test_unresolved_gallery_returns_empty_not_recommendation(self):
        html = (f'<main><section class="album"></section></main><aside class="gallery"><video src="{link(3)}"></video></aside>')
        self.assertEqual(discover_gallery(html, BASE).status, 'empty')

    def test_page_without_gallery_is_none(self):
        self.assertEqual(discover_gallery('<main><h1>Information</h1></main>', BASE).status, 'none')


if __name__ == '__main__':
    unittest.main()
