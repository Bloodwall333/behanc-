"""Deduplicate public album media and recover explicitly linked videos.

Does not circumvent logins, DRM, anti-bot measures, or private host validation.
Screen playlist source remains unchanged. Only /download invokes these helpers.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .link_media import MediaBatch, MediaResult, media_failure, safe_link
from .web import public_url

LOG = logging.getLogger('media_guard.download.reconcile')
VIDEO_SUFFIXES = ('.mp4', '.mov', '.m4v', '.webm', '.mkv', '.avi', '.m3u8')
PLAYER_HOSTS = ('youtube.com', 'youtube-nocookie.com', 'youtu.be', 'player.vimeo.com', 'vimeo.com')


class _PublicEmbeds(HTMLParser):
    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.urls = []
        self.has_video_tag = False
        self._jsonld = False
        self._jsonld_parts = []

    def _add(self, raw):
        if not isinstance(raw, str) or not 0 < len(raw) <= 2048:
            return
        if raw.startswith(('data:', 'blob:', 'javascript:')):
            return
        url = urljoin(self.base, raw)
        parsed = urlsplit(url)
        if parsed.scheme == 'https' and public_url(url) and url not in self.urls:
            self.urls.append(url)

    def handle_data(self, data):
        if self._jsonld and sum(len(x) for x in self._jsonld_parts) < 120_000:
            self._jsonld_parts.append(data)

    def handle_endtag(self, tag):
        if tag != 'script' or not self._jsonld:
            return
        self._jsonld = False
        try:
            content = json.loads(''.join(self._jsonld_parts))
        except (ValueError, TypeError):
            return
        finally:
            self._jsonld_parts = []
        # Only explicitly published VideoObject entries, not arbitrary JS data.
        def walk(entry, depth=0):
            if depth > 6:
                return
            if isinstance(entry, list):
                for child in entry[:20]:
                    walk(child, depth+1)
            elif isinstance(entry, dict):
                kind = entry.get('@type')
                kinds = kind if isinstance(kind, list) else [kind]
                if any(str(x).endswith('VideoObject') for x in kinds):
                    self.has_video_tag = True
                    for field in ('contentUrl', 'embedUrl'):
                        links = entry.get(field)
                        for link in (links if isinstance(links, list) else [links]):
                            self._add(link)
                for field in ('@graph', 'video', 'mainEntity', 'hasPart'):
                    if field in entry:
                        walk(entry[field], depth+1)
        walk(content)

    def handle_starttag(self, tag, pairs):
        attrs = dict(pairs)
        if tag == 'video':
            self.has_video_tag = True
        if tag == 'script' and (attrs.get('type') or '').lower() == 'application/ld+json':
            self._jsonld = True
            self._jsonld_parts = []
        if tag != 'iframe':
            return
        raw = attrs.get('src') or attrs.get('data-src')
        if not raw or raw.startswith(('data:', 'blob:', 'javascript:')):
            return
        url = urljoin(self.base, raw)
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or not public_url(url):
            return
        host = (parsed.hostname or '').lower()
        path = parsed.path.lower()
        # Only explicit public video players, not arbitrary embedded websites.
        allowed = (any(host == d or host.endswith('.' + d) for d in PLAYER_HOSTS)
                   or '/embed/' in path or '/player/' in path)
        if allowed:
            self._add(url)


def public_video_candidates(html: str, base: str):
    parser = _PublicEmbeds(base)
    parser.feed(html[:1_000_000])
    return parser.urls[:3], parser.has_video_tag


def _media_kind(item):
    return str(getattr(item, 'kind', '')).lower()


def _group(raw):
    return list(raw.items) if isinstance(raw, MediaBatch) else [raw]


def _file_hash(path: Path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


async def unique_media(items):
    """Strong hash comparisons only for equal sizes; stable first-occurrence order."""
    sized = {}
    ordered = []
    for item in items:
        path = Path(item.file)
        if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
            continue
        sized.setdefault(path.stat().st_size, []).append(item)
    repeated_sizes = {size for size, group in sized.items() if len(group) > 1}
    seen = set()
    for item in items:
        path = Path(item.file)
        if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
            continue
        key = ('unique', str(path.resolve()))
        if path.stat().st_size in repeated_sizes:
            key = ('sha256', path.stat().st_size, await asyncio.to_thread(_file_hash, path))
        if key in seen:
            LOG.info('Duplicate gallery media skipped: kind=%s', _media_kind(item))
            continue
        seen.add(key)
        ordered.append(item)
    return ordered


async def _candidate_page(source, page, folder, notice, ix):
    await source.s.web.validate(page)
    # yt-dlp handles supported public video player pages, HLS playlists and MP4.
    target = folder / f'video_recovery_{ix}'
    target.mkdir(parents=True, exist_ok=True)
    return await source._extract_video(page, target, notice)


async def reconcile_download(source, result, page_url, folder, notice):
    """Return original items + any separately discovered video, deduplicated.

    When video recovery is impossible, keep successfully downloaded photos;
    the progress report discloses that a visible player could not be fetched.
    """
    items = _group(result)
    if not isinstance(result, MediaBatch):
        return result
    old_truncated = bool(result.truncated)
    if not items or any(_media_kind(item) == 'video' for item in items):
        distinct = await unique_media(items)
        return MediaBatch(distinct, result.source, old_truncated or len(distinct) < len(items))
    if len(items) >= source.max_items:
        return result
    # We only retry when the public HTML explicitly advertises a video. Never
    # turn every image gallery into a speculative video scraper.
    try:
        sources = await source._html_video_sources(page_url)
        cache = getattr(source, '_last_html_page', None)
        html = cache[1] if isinstance(cache, tuple) and cache[0] == page_url else ''
        embeds, has_video = public_video_candidates(html, page_url)
        announced = list(dict.fromkeys([*sources, *embeds]))[:3]
        if not has_video and not announced:
            distinct = await unique_media(items)
            return MediaBatch(distinct, result.source, old_truncated or len(distinct) < len(items))
    except (ValueError, OSError, RuntimeError) as exc:
        LOG.info('Public video discovery unavailable: %s', type(exc).__name__)
        return result
    attempts = [*announced]
    if has_video or announced:
        attempts.append(page_url)  # Last resort: site's public video extractor.
    attempts = list(dict.fromkeys(attempts))[:4]
    recovered = []
    for index, page in enumerate(attempts, 1):
        try:
            media = await _candidate_page(source, safe_link(page), folder, notice, index)
            candidates = [item for item in _group(media) if _media_kind(item) == 'video']
            if candidates:
                recovered.extend(candidates)
                break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.info('Video recovery %d failed: %s', index, type(exc).__name__)
    if not recovered:
        await notice({'stage': 'item_skipped', 'item_index': len(items) + 1,
                      'total_items': len(items) + 1,
                      'reason': 'A video player was detected, but its public video could not be retrieved.'})
    combined = await unique_media([*items, *recovered])
    # Respect existing resource and item limits; never silently downgrade video quality.
    output = []
    total = 0
    for item in combined:
        if len(output) >= source.max_items or total + item.size > source.max_total_bytes:
            old_truncated = True
            continue
        output.append(item)
        total += item.size
    return MediaBatch(output, result.source, old_truncated or (not recovered) or len(output) < len(combined))
