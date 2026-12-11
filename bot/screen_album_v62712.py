"""Bounded, site-agnostic HTML video playlist improvement for Media Guard.

Only public direct HTTP(S) sources surfaced by the page are considered. No JS
execution, credentials, access-control bypass, watermark or DRM circumvention.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .link_gallery import extract_video_links

LOG = logging.getLogger('media_guard.screen.album')
_VIDEO_ENDINGS = ('.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi', '.ts')
_IMAGE_ENDINGS = ('.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.svg', '.avif')


def _direct_video(value: object, origin: str, *, declared=False) -> str | None:
    if not isinstance(value, str) or not 0 < len(value) <= 2048:
        return None
    value = value.strip()
    if not value or value.startswith(('blob:', 'data:', 'javascript:')):
        return None
    result = urljoin(origin, value)
    parsed = urlsplit(result)
    if parsed.scheme != 'https' or not parsed.hostname:
        return None
    ext = parsed.path.lower()
    if ext.endswith(_IMAGE_ENDINGS):
        return None
    if ext.endswith(_VIDEO_ENDINGS) or (declared and not ext.endswith(('.html', '.htm', '.php', '.aspx'))):
        return result
    return None


class _VideoElements(HTMLParser):
    """Find HTML5 direct source attributes and bounded schema.org VideoObjects."""
    def __init__(self, origin):
        super().__init__(convert_charrefs=True)
        self.origin = origin
        self.videos = []
        self.fallbacks = []
        self.jsonld = []
        self._inside_ld = False
        self._ld_parts = []

    def _append(self, raw, *, declared=False, fallback=False):
        url = _direct_video(raw, self.origin, declared=declared)
        if url:
            (self.fallbacks if fallback else self.videos).append(url)

    def handle_starttag(self, tag, attrs):
        attrs = {k.lower(): v for k, v in attrs if k}
        if tag == 'script' and (attrs.get('type') or '').lower() == 'application/ld+json':
            self._inside_ld = True
            self._ld_parts = []
            return
        if tag in ('video', 'source'):
            for key in ('src', 'data-src', 'data-video-src', 'data-video', 'data-mp4', 'data-file'):
                if attrs.get(key):
                    self._append(attrs[key], declared=True)
            for key in ('data-hd', 'data-sd'):
                if attrs.get(key):
                    self._append(attrs[key], declared=True)
        elif tag == 'a':
            href = attrs.get('href')
            typ = (attrs.get('type') or attrs.get('data-mime') or '').lower()
            self._append(href, declared=typ.startswith('video/'))
        elif tag == 'meta' and (attrs.get('property') or '').lower() in (
            'og:video', 'og:video:url', 'og:video:secure_url'):
            self._append(attrs.get('content'), fallback=True)

    def handle_data(self, data):
        if self._inside_ld and sum(map(len, self._ld_parts)) < 128000:
            self._ld_parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self._inside_ld:
            self._inside_ld = False
            if self._ld_parts:
                self.jsonld.append(''.join(self._ld_parts)[:128000])
            self._ld_parts = []


def _jsonld_direct(text, origin, max_entries):
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return []
    out = []
    stack = [obj]
    visited = 0
    while stack and visited < 240 and len(out) < max_entries:
        value = stack.pop()
        visited += 1
        if isinstance(value, list):
            stack.extend(value[:80])
        elif isinstance(value, dict):
            typ = value.get('@type')
            types = [typ] if isinstance(typ, str) else typ if isinstance(typ, list) else []
            if any(str(x).lower() == 'videoobject' for x in types):
                content = value.get('contentUrl')
                if isinstance(content, list):
                    values = content[:30]
                else:
                    values = [content]
                for item in values:
                    src = _direct_video(item, origin, declared=True)
                    if src:
                        out.append(src)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    stack.append(child)
    return out


def collect_video_candidates(html: str, origin: str, limit: int = 40) -> list[str]:
    """Merge HTML5 and JSON-LD original videos; omit covers and repeated URLs."""
    limit = max(1, min(120, int(limit)))
    baseline, _ = extract_video_links(html, origin, limit=limit * 4)
    parser = _VideoElements(origin)
    parser.feed(html[:1_000_000])
    ld = []
    for raw in parser.jsonld[:30]:
        ld.extend(_jsonld_direct(raw, origin, limit * 4))
    seen = set()
    result = []
    for raw in (*parser.videos, *baseline, *ld):
        clean = _direct_video(raw, origin, declared=True)
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
            if len(result) >= limit:
                return result
    # Never add OG video when real per-item sources already exist.
    if not result:
        for raw in parser.fallbacks:
            clean = _direct_video(raw, origin, declared=True)
            if clean and clean not in seen:
                seen.add(clean)
                result.append(clean)
                if len(result) >= limit:
                    break
    return result


def _transient(exc: Exception) -> bool:
    """Retry network interruptions only, not permissions or invalid content."""
    msg = str(exc).casefold()
    if any(term in msg for term in ('403', '401', '404', 'access denied', 'forbidden',
                                      'not recognized as video', 'unsupported video',
                                      'restricted', 'drm', 'authentication')):
        return False
    return isinstance(exc, (TimeoutError, ConnectionError, OSError)) or any(
        term in msg for term in ('timeout', 'timed out', 'connection reset',
                                'connection closed', 'readerror', 'remoteprotocolerror',
                                'http 429', 'http 500', 'http 502', 'http 503',
                                'http 504', 'temporarily unavailable'))


async def retrieve_screen_video(extractor, candidate, part, progress, *, referer):
    """A fresh per-item destination on retries avoids reusing corrupt partials.

    Preserves the installed downloader, MIME checks, existing limits, cookies,
    transport settings, and the *same* referer validation as before.
    """
    tries = int(os.environ.get('SCREEN_ALBUM_RETRIES', '2'))
    tries = max(0, min(3, tries)) + 1
    for attempt in range(tries):
        try:
            return await extractor._retrieve(candidate, part, progress, referer=referer)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if attempt + 1 == tries or not _transient(exc):
                raise
            LOG.warning('Screen album source interrupted; retrying entry | attempt=%d | error=%s',
                        attempt + 1, type(exc).__name__)
            await progress({'stage': 'retrying', 'attempt': attempt + 2,
                            'reason': 'Transient source interruption'})
            if part.is_dir():
                await asyncio.to_thread(shutil.rmtree, part, True)
                part.mkdir(parents=True, exist_ok=True)
            await asyncio.sleep(min(4.0, 0.8 * (2 ** attempt)))
    raise RuntimeError('Unreachable retry state')


def screen_movie_download_timeout(max_seconds, *, screen=True):
    """Bounded transfer budget for large permitted video files, not stream duration."""
    if not screen:
        return min(480, int(max_seconds))
    raw = os.environ.get('SCREEN_MOVIE_DOWNLOAD_TIMEOUT', '3600')
    try:
        limit = min(7200, max(600, int(raw)))
    except (ValueError, TypeError):
        limit = 3600
    return min(limit, int(max_seconds))
