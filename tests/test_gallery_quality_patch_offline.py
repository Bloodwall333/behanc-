"""Offline tests; synthetic generic public gallery fixtures only."""
from pathlib import Path
from types import SimpleNamespace
from bot.link_gallery import extract_gallery
from bot.link_media import LinkMedia


def test_prefers_explicit_full_size_data_original_over_preview():
    html = '<main class="gallery"><img data-src="https://cdn.example.org/preview.jpg" data-original="https://cdn.example.org/original.jpg"></main>'
    urls, limited = extract_gallery(html, 'https://gallery.example.org/', limit=5)
    assert urls == ['https://cdn.example.org/original.jpg']
    assert not limited


def test_prefers_largest_srcset_candidate_over_thumbnail_src():
    html = '<main class="gallery"><img src="https://cdn.example.org/tiny.jpg" srcset="https://cdn.example.org/medium.jpg 480w, https://cdn.example.org/high.jpg 1920w, https://cdn.example.org/small.jpg 120w"></main>'
    urls, _ = extract_gallery(html, 'https://gallery.example.org/', limit=5)
    assert urls == ['https://cdn.example.org/high.jpg']


def test_linked_full_image_prevents_duplicate_preview():
    html = '<main class="gallery"><a href="https://cdn.example.org/full.jpg"><img src="https://cdn.example.org/thumb.jpg"></a></main>'
    urls, _ = extract_gallery(html, 'https://gallery.example.org/', limit=5)
    assert urls == ['https://cdn.example.org/full.jpg']


def test_gallery_mixed_video_and_image_keeps_order():
    html = '<main class="gallery"><img data-original="https://cdn.example.org/one.png"><video src="https://cdn.example.org/two.mp4"></video></main>'
    urls, _ = extract_gallery(html, 'https://gallery.example.org/', limit=5)
    assert urls == ['https://cdn.example.org/one.png', 'https://cdn.example.org/two.mp4']


def test_gallery_thumbnail_detector_with_real_images(tmp_path):
    from PIL import Image
    dl = LinkMedia(SimpleNamespace())
    small = tmp_path / 'thumb.png'
    Image.new('RGB', (150, 200)).save(small)
    assert dl._gallery_thumbnail(SimpleNamespace(kind='photo', file=small, size=small.stat().st_size))
    big = tmp_path / 'full.png'
    Image.new('RGB', (900, 1200)).save(big)
    assert not dl._gallery_thumbnail(SimpleNamespace(kind='photo', file=big, size=big.stat().st_size))
    assert not dl._gallery_thumbnail(SimpleNamespace(kind='video', file=big, size=big.stat().st_size))
