"""Conservative HTML5 public-media gallery discovery.

No browser emulation, cookies, scripts, authentication, or DRM workarounds.
Only visible HTML <figure>/<main>/<article> or explicitly labelled gallery
containers contribute image/video URL candidates.
"""
from __future__ import annotations

from html.parser import HTMLParser
import json
from urllib.parse import urljoin, urlsplit

_ALLOWED_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.mp4', '.m4v', '.webm', '.mov', '.mkv', '.avi'}
_HINTS = ('gallery', 'album', 'media-grid', 'photo-list', 'collection', 'slideshow', 'photo-grid')


def _media_extension(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return any(path.endswith(ext) for ext in _ALLOWED_EXT)


def _largest_srcset(raw: str) -> str | None:
    """Select the best explicitly advertised responsive image without fetching it."""
    best = None
    weight = -1.0
    for part in raw.split(','):
        tokens = part.strip().split()
        if not tokens:
            continue
        url = tokens[0]
        if url.startswith(('data:', 'blob:')):
            continue
        score = 1.0
        if len(tokens) > 1:
            descriptor = tokens[-1].lower()
            try:
                if descriptor.endswith('w'):
                    score = float(descriptor[:-1])
                elif descriptor.endswith('x'):
                    score = float(descriptor[:-1]) * 1000
            except ValueError:
                continue
        if score > weight:
            best, weight = url, score
    return best


class GalleryHTMLParser(HTMLParser):
    def __init__(self, origin: str):
        super().__init__(convert_charrefs=True)
        self.origin = origin
        self.stack = []
        self.candidates = []
        self._seen = set()
        self._meta_image = None
        self._inside_video = 0

    def _add(self, raw, allow_without_extension=False):
        if not raw or len(raw) > 2048:
            return
        value = urljoin(self.origin, raw.strip())
        if urlsplit(value).scheme != 'https' or not urlsplit(value).hostname:
            return
        if not allow_without_extension and not _media_extension(value):
            return
        if value not in self._seen:
            self._seen.add(value)
            self.candidates.append(value)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        cls = (attrs.get('class') or '') + ' ' + (attrs.get('id') or '')
        gallery_context = tag in ('figure', 'main', 'article') or any(s in cls.lower() for s in _HINTS)
        href = attrs.get('href') or attrs.get('data-href') if tag == 'a' else None
        direct_anchor = bool(href and _media_extension(href))
        self.stack.append((tag, gallery_context, direct_anchor))
        inside = any(active for _, active, _ in self.stack)
        if tag == 'meta' and attrs.get('property') in ('og:image', 'og:video'):
            self._meta_image = attrs.get('content')
        if not inside:
            return
        if tag == 'img':
            width, height = attrs.get('width'), attrs.get('height')
            try:
                if width and height and (int(width) < 180 or int(height) < 180):
                    return
            except ValueError:
                pass
            # Prefer an explicit full-size asset over the lazy-loading preview.
            # Direct-media anchors enclosing an <img> already contributed the
            # intended image; do not add their separate thumbnail again.
            linked_original = any(
                linked for tag_name, active, linked in self.stack
                if tag_name == 'a'
            )
            if linked_original:
                return
            srcset = attrs.get('data-srcset') or attrs.get('srcset') or ''
            raw = (attrs.get('data-original') or attrs.get('data-full') or
                   attrs.get('data-full-src') or attrs.get('data-image') or
                   _largest_srcset(srcset) or attrs.get('data-src') or attrs.get('src'))
            self._add(raw, allow_without_extension=True)
        elif tag == 'video':
            for key in ('src', 'data-src', 'data-video-src', 'data-video-url', 'data-video'):
                if attrs.get(key):
                    self._add(attrs[key], allow_without_extension=True)
                    break
        elif tag == 'source':
            # Only video sources, or legitimate image elements, not audio tracks.
            kind = (attrs.get('type') or '').lower()
            src = attrs.get('src') or attrs.get('data-src') or attrs.get('data-video-src')
            if not kind or kind.startswith('video/') or _media_extension(src or ''):
                self._add(src, allow_without_extension=True)
        elif tag == 'a':
            href = attrs.get('href') or attrs.get('data-href')
            mime = (attrs.get('type') or attrs.get('data-type') or attrs.get('data-mime') or '').lower()
            # Extensionless downloads are accepted only when HTML explicitly
            # declares them as image or video. The downloader checks MIME too.
            self._add(href, allow_without_extension=mime.startswith(('video/', 'image/')))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def extract_gallery(html: str, origin: str, *, limit: int = 20) -> tuple[list[str], bool]:
    reader = GalleryHTMLParser(origin)
    reader.feed(html)
    sources = reader.candidates
    # An OpenGraph cover alone is not a gallery. Treat it as a fallback only
    # when a page explicitly presents other visible media.
    if sources and reader._meta_image and reader._meta_image not in sources:
        pass
    return sources[:limit], len(sources) > limit


def _json_ld_video_urls(value, *, depth=0):
    """Inspect explicitly published schema.org VideoObject.contentUrl only."""
    if depth > 8:
        return []
    if isinstance(value, list):
        return [url for item in value[:40] for url in _json_ld_video_urls(item, depth=depth+1)]
    if not isinstance(value, dict):
        return []
    kind = value.get('@type')
    kinds = kind if isinstance(kind, list) else [kind]
    if any(isinstance(t, str) and t.endswith('VideoObject') for t in kinds):
        found = value.get('contentUrl') or value.get('contentURL')
        urls = found if isinstance(found, list) else [found]
        return [url for url in urls if isinstance(url, str) and len(url) <= 2048]
    return [url for key, item in list(value.items())[:40]
            if key in ('@graph', 'video', 'mainEntity', 'hasPart', 'itemListElement')
            for url in _json_ld_video_urls(item, depth=depth+1)]


class VideoHTMLParser(HTMLParser):
    """HTML5 video sources and explicit video download anchors, in document order."""
    def __init__(self, origin):
        super().__init__(convert_charrefs=True)
        self.origin = origin
        self.sources = []
        self.seen = set()
        self.fallback_sources = []
        self._jsonld = False
        self._jsonld_body = []

    def _add(self, raw, *, fallback=False):
        if not raw or not isinstance(raw, str) or len(raw) > 2048:
            return
        url = urljoin(self.origin, raw.strip())
        if urlsplit(url).scheme == 'https' and urlsplit(url).hostname and url not in self.seen:
            self.seen.add(url)
            (self.fallback_sources if fallback else self.sources).append(url)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == 'script' and (attrs.get('type') or '').lower() == 'application/ld+json':
            self._jsonld = True
            self._jsonld_body = []
        elif tag == 'video':
            for key in ('src','data-src','data-video-src','data-video','data-video-url',
                        'data-video-file','data-mp4','data-full-video'):
                self._add(attrs.get(key))
        elif tag in ('div', 'figure'):
            # These attributes must be explicitly video-labelled by the page.
            for key in ('data-video-url','data-video-src','data-video-file'):
                self._add(attrs.get(key))
        elif tag == 'source':
            src = attrs.get('src') or attrs.get('data-src')
            if (attrs.get('type') or '').lower().startswith('video/') or _video_extension(src):
                self._add(src)
        elif tag == 'a' and _video_extension(attrs.get('href', '')):
            self._add(attrs.get('href'))
        elif tag == 'meta' and attrs.get('property') in ('og:video', 'og:video:url', 'og:video:secure_url'):
            # Player-page metadata is a fallback, not an extra playlist item.
            self._add(attrs.get('content'), fallback=True)

    def handle_data(self, data):
        if self._jsonld and sum(len(part) for part in self._jsonld_body) < 160_000:
            self._jsonld_body.append(data)

    def handle_endtag(self, tag):
        if tag != 'script' or not self._jsonld:
            return
        self._jsonld = False
        try:
            record = json.loads(''.join(self._jsonld_body))
        except (json.JSONDecodeError, ValueError):
            return
        finally:
            self._jsonld_body = []
        for url in _json_ld_video_urls(record):
            self._add(url)


def _video_extension(value):
    if not value:
        return False
    return urlsplit(value).path.lower().endswith(('.mp4', '.m4v', '.webm', '.mov', '.mkv', '.avi'))


def extract_video_links(html, origin, *, limit=20):
    parser = VideoHTMLParser(origin)
    parser.feed(html)
    sources = parser.sources or parser.fallback_sources
    return sources[:limit], len(sources) > limit
