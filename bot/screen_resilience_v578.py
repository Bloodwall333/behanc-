"""Resilient discovery for public, non-DRM HTML5 video pages.

Optional hooks on the existing LinkMedia implementation. This intentionally
never supplies cookies, solves challenges, circumvents DRM, or connects to
private networks. Failed sources are isolated from the MediaGuard call loop.
"""
from __future__ import annotations

import asyncio
from .screen_protocol_v6274 import iter_screen_sources  # MG6274_RESILIENCE
import json
import logging
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

LOG = logging.getLogger('media_guard.screen_resilience')

SUPPORTED_MEDIA_PATHS = ('.mp4', '.webm', '.mov', '.mkv', '.m4v', '.m3u8', '.mpd')
JSONLD_MAX_BYTES = 120_000


class _StructuredVideoParser(HTMLParser):
    """Read JSON-LD metadata only, without evaluating JavaScript."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.capture = False
        self.parts: list[str] = []
        self.documents: list[str] = []
        self.limit = JSONLD_MAX_BYTES

    def handle_starttag(self, tag, attrs):
        if tag.lower() != 'script' or self.capture:
            return
        values = {k.lower(): (v or '') for k, v in attrs if k}
        if values.get('type', '').lower().split(';', 1)[0].strip() == 'application/ld+json':
            self.capture = True
            self.parts = []
            self.limit = JSONLD_MAX_BYTES

    def handle_data(self, data):
        if not self.capture or self.limit <= 0:
            return
        self.parts.append(data[:self.limit])
        self.limit -= len(data)

    def handle_endtag(self, tag):
        if tag.lower() == 'script' and self.capture:
            self.documents.append(''.join(self.parts))
            self.capture = False
            self.parts = []


def public_structured_video_urls(html: str, page_url: str, *, limit=12) -> list[str]:
    """Explicit JSON-LD VideoObject.contentUrl values, not generic page links.

    Only absolute public HTTPS media URLs are accepted. The call site also
    applies the existing MediaGuard URL/DNS security validation before GET.
    """
    from .link_media import safe_link

    if len(html) > 1_000_000 or limit < 1:
        return []
    parser = _StructuredVideoParser()
    parser.feed(html)
    results, seen = [], set()
    visited = [0]

    def visit(value, depth=0):
        if depth > 10 or visited[0] >= 400 or len(results) >= limit:
            return
        visited[0] += 1
        if isinstance(value, list):
            for item in value[:50]:
                visit(item, depth + 1)
        elif isinstance(value, dict):
            tag = value.get('@type') or value.get('type') or ''
            kinds = tag if isinstance(tag, list) else [tag]
            is_video = any(isinstance(k, str) and k.lower().split('/')[-1] == 'videoobject' for k in kinds)
            if is_video:
                raw = value.get('contentUrl')
                if isinstance(raw, str) and len(raw) <= 2048:
                    absolute = urljoin(page_url, raw)
                    try:
                        absolute = safe_link(absolute)
                    except (ValueError, TypeError):
                        absolute = None
                    if absolute is not None:
                        path = urlsplit(absolute).path.lower()
                        declared = str(value.get('encodingFormat') or '').lower()
                        if (path.endswith(SUPPORTED_MEDIA_PATHS) or
                                declared.startswith(('video/', 'application/vnd.apple.mpegurl'))):
                            if absolute not in seen:
                                seen.add(absolute)
                                results.append(absolute)
            # Walk only structural containers, not arbitrary metadata entries.
            for key in ('@graph', 'mainEntity', 'video', 'itemListElement'):
                if key in value:
                    visit(value[key], depth + 1)

    for document in parser.documents[:8]:
        try:
            visit(json.loads(document))
        except (ValueError, TypeError, RecursionError):
            continue
        if len(results) >= limit:
            break
    return results[:limit]


async def _get_header_probe(media, value, *, referer=None):
    """Verify HEAD=404/410 using one lightweight streaming GET request.

    A successful GET is sufficient to disprove an unreliable HEAD response;
    it is not an alternate authentication strategy and never reads a video body.
    """
    from .link_media import safe_link, public_referer
    from .network_safety import public_client

    current = safe_link(value)
    headers = {'User-Agent': 'Mozilla/5.0 (compatible; MediaGuard/4.6)'}
    ref = public_referer(referer)
    if ref:
        headers['Referer'] = ref
    async with public_client(timeout=httpx.Timeout(12, connect=7), headers=headers) as client:
        for _ in range(6):
            await media.s.web.validate(current)
            async with client.stream('GET', current) as response:
                if response.is_redirect:
                    target = response.headers.get('location')
                    if not target:
                        return None
                    current = safe_link(urljoin(current, target))
                    continue
                status = response.status_code
                # Do not retry access denials or throttling, and do not download
                # a page or media payload during a probe.
                if status not in (200, 206):
                    return None
                ctype = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                size_str = response.headers.get('content-length', '')
                size = int(size_str) if size_str.isdigit() and status == 200 else None
                return current, {'type': ctype, 'size': size}, status
    return None


def install(LinkMedia):
    """Apply additive, idempotent hooks without replacing the call/voice stack."""
    if getattr(LinkMedia, '_screen_resilience_v578', False):
        return

    original_resolve = LinkMedia.resolve
    original_html_video_sources = LinkMedia._html_video_sources
    original_screen_sources = LinkMedia.screen_sources

    async def resilient_resolve(self, value, *, referer=None):
        resolved, metadata, status = await original_resolve(self, value, referer=referer)
        if status not in (404, 410):
            return resolved, metadata, status
        try:
            recovery = await _get_header_probe(self, resolved, referer=referer)
        except (httpx.HTTPError, asyncio.TimeoutError, OSError, ValueError) as exc:
            LOG.debug('HEAD fallback GET failed (%s)', type(exc).__name__)
            recovery = None
        if recovery:
            LOG.info('HEAD returned HTTP %s but public GET succeeded', status)
            return recovery
        return resolved, metadata, status

    async def resilient_html_sources(self, url):
        sources = await original_html_video_sources(self, url)
        if sources:
            self._v578_html_candidates = len(sources)
            return sources
        cached = getattr(self, '_last_html_page', None)
        if not cached or cached[0] != url:
            return sources
        extra = public_structured_video_urls(cached[1], url,
                          limit=min(getattr(self, 'max_items', 12), 12))
        self._v578_html_candidates = len(extra)
        return extra

    async def resilient_screen_sources(self, url, folder, notify, *, fast=False, mega_selection=None):
        self._v578_html_candidates = 0
        delivered = 0
        async for media in iter_screen_sources(original_screen_sources(
                self, url, folder, notify, fast=fast, mega_selection=mega_selection)):
            delivered += 1
            yield media
        # Old behavior returned silently when HTML declared video links but
        # every one was expired/unavailable. Try yt-dlp's ordinary public
        # extractor on the original page exactly once before giving up.
        # MEGA folders are always controlled by the explicit folder picker.
        # Never run unrelated HTML/yt-dlp recovery for a MEGA-selected folder.
        from .mega_media import is_mega_url
        # The v6.25.8 primary /screen path already performed the safe
        # page-level fallback; do not download or inspect the page twice.
        if getattr(self, '_screen_stream_v6258', False):
            return
        if delivered or mega_selection is not None or is_mega_url(url) or not self._v578_html_candidates:
            return
        await notify({'stage': 'retry', 'message':
            'Public HTML video links unavailable; trying the source page extractor.'})
        LOG.info('All %d public HTML video candidates failed; one extractor fallback',
                 self._v578_html_candidates)
        result = await self._extract_video(url, folder, notify)
        from .link_media import MediaBatch
        if isinstance(result, MediaBatch):
            for item in result.items:
                if item.kind == 'video':
                    yield item
        elif result.kind == 'video':
            yield result

    LinkMedia.resolve = resilient_resolve
    LinkMedia._html_video_sources = resilient_html_sources
    LinkMedia.screen_sources = resilient_screen_sources
    LinkMedia._screen_resilience_v578 = True
