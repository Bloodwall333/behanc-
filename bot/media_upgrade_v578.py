"""V5.7.8 optional public-page screen extraction and music-search resilience.

This module is intentionally additive. It patches only the LinkMedia screen
route and MusicMedia.lookup when installed by the versioned hook. Never fetches
private media, executes page JS, carries cookies or bypasses DRM/access gates.
"""
from __future__ import annotations

import asyncio
from .screen_protocol_v6274 import iter_screen_sources  # MG6274_UPGRADE
from .screen_stability_v6273 import iter_items  # MG6273_NORMALIZE_UPGRADE
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
from urllib.parse import urljoin, urlsplit

LOG = logging.getLogger('media_guard.media_v578')


class PageMediaParser(HTMLParser):
    """Find explicit, publicly declared video references; ignore page artwork."""
    def __init__(self, page):
        super().__init__(convert_charrefs=True)
        self.page = page
        self.direct = []
        self.embeds = []
        self._seen = set()
        self._script = False
        self._scripts = []
        self._script_size = 0
        self._pieces = []

    def _accept(self, value, *, iframe=False):
        from .link_media import safe_link
        if not isinstance(value, str) or not value or len(value) > 2048:
            return
        try:
            resolved = safe_link(urljoin(self.page, value.strip()))
        except (ValueError, TypeError):
            return
        if resolved == self.page or resolved in self._seen:
            return
        if iframe:
            parts = urlsplit(resolved)
            host, path = (parts.hostname or '').lower(), parts.path.lower()
            # Explicit video players only; never traverse every iframe/advertisement.
            known = ('youtube.com', 'youtube-nocookie.com', 'youtu.be', 'vimeo.com',
                     'dailymotion.com', 'dai.ly', 'player.twitch.tv', 'streamable.com',
                     'rumble.com', 'odysee.com', 'bitchute.com')
            if not (host in known or any(host.endswith('.'+h) for h in known)
                    or re.search(r'/(embed|player|video)/', path)):
                return
        self._seen.add(resolved)
        (self.embeds if iframe else self.direct).append(resolved)

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == 'meta':
            key = (data.get('property') or data.get('name') or '').lower()
            if key in ('og:video','og:video:url','og:video:secure_url',
                       'twitter:player:stream','twitter:player:stream:url'):
                self._accept(data.get('content'))
            elif key == 'twitter:player':
                self._accept(data.get('content'), iframe=True)
        elif tag == 'video':
            for attr in ('src','data-src','data-video-src','data-video-url'):
                self._accept(data.get(attr))
        elif tag == 'source':
            typ = (data.get('type') or '').lower()
            url = data.get('src') or data.get('data-src')
            if typ.startswith('video/') or (url and urlsplit(url).path.lower().endswith(
                    ('.mp4','.webm','.m3u8','.mov','.mkv'))):
                self._accept(url)
        elif tag == 'iframe':
            self._accept(data.get('src') or data.get('data-src'), iframe=True)
        elif tag == 'script':
            typ = (data.get('type') or '').lower()
            self._script = typ == 'application/ld+json'
            self._pieces = []
            self._script_size = 0

    def handle_data(self, data):
        if self._script and self._script_size + len(data) < 100_000:
            self._pieces.append(data)
            self._script_size += len(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self._script:
            self._script = False
            if self._pieces and len(self._scripts) < 8:
                self._scripts.append(''.join(self._pieces))
            self._pieces = []

    def _ld_items(self, value, depth=0):
        if depth > 5:
            return
        if isinstance(value, list):
            for item in value[:30]:
                yield from self._ld_items(item, depth + 1)
        elif isinstance(value, dict):
            typ = value.get('@type') or ''
            types = typ if isinstance(typ, list) else [typ]
            if any(isinstance(t, str) and 'VideoObject' in t for t in types):
                for key in ('contentUrl','embedUrl'):
                    candidate = value.get(key)
                    if isinstance(candidate, str):
                        self._accept(candidate, iframe=(key == 'embedUrl'))
            for key in ('@graph','mainEntity','video','itemListElement'):
                if key in value:
                    yield from self._ld_items(value[key], depth+1)
        return

    def media(self, limit=6):
        for raw in self._scripts:
            try:
                list(self._ld_items(json.loads(raw)))
            except (ValueError, TypeError, RecursionError):
                pass
        return (self.direct + self.embeds)[:limit]


def page_candidates(html: str, page: str, *, limit=6) -> list[str]:
    if not isinstance(html, str) or len(html) > 1_000_000:
        return []
    parser = PageMediaParser(page)
    parser.feed(html)
    return parser.media(limit)


def _music_candidates(info):
    if not isinstance(info, dict):
        return []
    items = info.get('entries')
    if not isinstance(items, list):
        items = [info]
    return [x for x in items if isinstance(x, dict)][:6]


def select_music(info, query, requester, max_duration):
    from .music_media import Track, safe_meta_url
    from .web import public_url
    from .music_media import MusicError
    terms = set(re.findall(r'[\w\u00c0-\u024f]+', query.casefold()))
    ranked = []
    for index, record in enumerate(_music_candidates(info)):
        try:
            url = safe_meta_url(record.get('webpage_url') or record.get('original_url') or '')
            length = int(float(record.get('duration') or 0))
            if not 1 <= length <= max_duration:
                continue
            title = str(record.get('track') or record.get('title') or 'Untitled')[:160]
            artist = str(record.get('artist') or record.get('uploader') or record.get('creator') or 'Unknown artist')[:110]
            score = len(terms.intersection(re.findall(r'[\w\u00c0-\u024f]+', (title+' '+artist).casefold())))
            image = record.get('thumbnail') or ''
            if not isinstance(image, str) or not public_url(image):
                image = ''
            ranked.append((score, -index, Track(title, artist, length, url, image,
                          'SoundCloud' if 'soundcloud' in urlsplit(url).netloc else 'YouTube', requester)))
        except (TypeError, ValueError, OverflowError, MusicError):
            continue
    return max(ranked, default=(None, None, None))[2]


def _is_named_query(query):
    if not isinstance(query, str):
        return False
    return not bool(re.match(r'^\s*(https?://|[a-zA-Z][\w+.-]*:|//)', query))


def install_music(namespace):
    klass = namespace.get('MusicMedia')
    if not klass or not hasattr(klass, 'lookup'):
        raise RuntimeError('V5.7.8 music lookup interface unavailable.')
    previous = klass.lookup
    if getattr(previous, '_v578', False):
        return

    async def lookup(self, query, requester=0):
        from .music_media import source_query, command, MusicError
        if not _is_named_query(query):
            # A URL must match its actual requested media; don't substitute songs.
            return await previous(self, query, requester)
        prepared = source_query(query)
        if not prepared.startswith('ytsearch1:'):
            return await previous(self, query, requester)
        try:
            return await previous(self, query, requester)
        except MusicError as first:
            msg = str(first).lower()
            # No retry on provider denial, queue limits, rate limiting or network errors.
            if not any(m in msg for m in ('no matching song','unable to interpret the track metadata',
                                          'selected source did not provide')):
                raise
        # Only broaden discovery after a definitive empty/invalid search.
        failures = []
        for prefix in ('ytsearch3:', 'scsearch3:'):
            try:
                raw = await command(['--ignore-config','--no-playlist','--dump-single-json',
                    '--skip-download','--socket-timeout','12','--', prefix + query.strip()], timeout=38)
                info = json.loads(raw)
                found = select_music(info, query, requester, self.max_duration)
                if found is not None:
                    return found
            except asyncio.CancelledError:
                raise
            except MusicError as exc:
                code = getattr(exc, 'code', '')
                # Do not hammer providers after a rate limit or challenge.
                if code in ('RATE_LIMIT','BOT_CHALLENGE','HTTP_403'):
                    raise
                failures.append(code or type(exc).__name__)
            except (ValueError, TypeError):
                failures.append('INVALID_METADATA')
        raise MusicError('no matching public track was found on YouTube or SoundCloud\n\ntry a more specific title or a direct track URL')

    lookup._v578 = True
    klass.lookup = lookup
    # Ensure fallback scsearch queries inherit the V5.7.7 provider cooldown.
    try:
        from . import music_reliability_v577 as reliability
    except ImportError:
        reliability = None
    if reliability is not None:
        old_provider = reliability.provider_for
        if not getattr(old_provider, '_v578', False):
            def provider_for(args):
                if args and str(args[-1]).startswith('scsearch'):
                    return 'soundcloud'
                return old_provider(args)
            provider_for._v578 = True
            reliability.provider_for = provider_for
    LOG.info('V5.7.8 music discovery fallback active')


def install_screen(namespace):
    klass = namespace.get('LinkMedia')
    if not klass or not hasattr(klass, 'screen_sources') or not hasattr(klass, '_html_video_sources'):
        raise RuntimeError('V5.7.8 screen interfaces unavailable.')
    existing = klass.screen_sources
    if getattr(existing, '_v578', False):
        return
    old_html = klass._html_video_sources
    old_screen = klass.screen_sources

    async def augmented_html(self, url):
        extracted = await old_html(self, url)
        if not self.screen:
            return extracted
        cached = getattr(self, '_last_html_page', None)
        extras = page_candidates(cached[1], url) if (cached and cached[0] == url) else []
        combined = list(dict.fromkeys([*extracted, *extras]))[:self.max_items]
        # Whether HTML returned candidates matters for page-level fallback.
        self._v578_last_html_had_candidates = bool(combined)
        return combined

    async def screen_sources(self, url, folder, notify, *, fast=False, mega_selection=None):
        # v6.25.8: the verified /screen pipeline handles direct MP4, HTML,
        # page extractors and MEGA; avoid repeating the legacy pre-probe.
        if getattr(self, '_screen_stream_v6258', False):
            async for media in old_screen(self, url, folder, notify, fast=fast,
                                           mega_selection=mega_selection):
                yield media
            return
        from .link_media import LinkMediaError, MediaBatch, safe_link
        from .progressive import ProgressiveSession, ProgressiveMedia, ProgressiveUnavailable
        from .call_media import probe_media
        from .mega_media import is_mega_url
        from urllib.parse import urlsplit
        if mega_selection is not None and not is_mega_url(url):
            raise LinkMediaError("MEGA selection is only valid for a MEGA share.")
        if not self.screen or mega_selection is not None or is_mega_url(url):
            # MEGA selection is authoritative: never reinterpret it as an HTML gallery.
            async for item in iter_screen_sources(old_screen(self, url, folder, notify, fast=fast,
                                         mega_selection=mega_selection)):
                yield item
            return
        self._v578_last_html_had_candidates = False
        # Public, direct faststart MP4s can begin playback while receiving bytes.
        # No arbitrary remote FFmpeg inputs and no private URLs are permitted.
        candidate = safe_link(url)
        if (not fast and os.getenv('SCREEN_DIRECT_PROGRESSIVE', '1') == '1'
                and urlsplit(candidate).path.lower().endswith('.mp4')):
            session = None
            try:
                resolved, meta, status = await self.resolve(candidate)
                if (status == 200 and meta.get('type') == 'video/mp4' and
                        (meta.get('size') is None or meta['size'] <= self.max_bytes)):
                    offer = {'url':resolved, 'title':Path(urlsplit(resolved).path).name[:150] or 'Direct video',
                             'duration':0, 'height':'source', 'headers':{}}
                    session = ProgressiveSession(self.s.config.data_dir, folder,
                                                 offer, max_bytes=self.max_bytes, notify=notify)
                    await session.start()
                    await notify({'stage':'buffering','title':offer['title'],'quality':'adaptive'})
                    await session.wait_ready(minimum_bytes=6*1024*1024,timeout=40)
                    probe = await probe_media(session.file)
                    if not any(s.get('codec_type') == 'video' for s in probe.get('streams',[])):
                        raise ProgressiveUnavailable('No decoded video stream in progressive file.')
                    duration = probe.get('format',{}).get('duration')
                    try: session.offer['duration'] = int(float(duration))
                    except (ValueError,TypeError): session.offer['duration'] = 0
                    session._v578_yielded = True
                    yield ProgressiveMedia(session)
                    return
            except asyncio.CancelledError:
                if session: await session.close()
                raise
            except (ValueError, OSError, asyncio.TimeoutError) as exc:
                LOG.info('Direct progressive not applicable; using full download (%s)',type(exc).__name__)
            finally:
                # Once yielded, screen owns and closes the stream after playback.
                if session and session.url and session._closed is False and \
                        getattr(session, '_v578_yielded', False) is False:
                    # Marking occurs below before yielding; this safeguard is
                    # intentionally left only for pre-yield failures.
                    await session.close()
        delivered = False
        original_error = None
        try:
            async for item in iter_screen_sources(old_screen(self, candidate, folder, notify, fast=fast,
                                         mega_selection=mega_selection)):
                delivered = True
                yield item
        except asyncio.CancelledError:
            raise
        except LinkMediaError as exc:
            original_error = exc
        if delivered:
            if original_error:
                raise original_error
            return
        # Original HTML candidate list may be inaccessible or unrelated to the
        # page. Use yt-dlp's generic page extractor as a final, bounded fallback.
        # Crucially, this path never runs for an ordinary working page.
        if self._v578_last_html_had_candidates:
            backup = folder / 'v578_page_fallback'
            backup.mkdir(parents=True, exist_ok=True)
            try:
                await notify({'stage':'extracting', 'source':'original public page'})
                result = await self._extract_video(candidate, backup, notify)
                items = result.items if isinstance(result, MediaBatch) else [result]
                videos = [item for item in items if item.kind == 'video']
                if videos:
                    for item in videos:
                        yield item
                    return
            except asyncio.CancelledError:
                raise
            except (LinkMediaError, OSError, ValueError) as exc:
                original_error = exc
        if original_error:
            raise LinkMediaError('No public playable video could be extracted. '
                                 'The page may require authorization, DRM, unsupported JavaScript, '
                                 'or its video may be unavailable. ' + str(original_error)[:130]) from original_error

    augmented_html._v578 = True
    screen_sources._v578 = True
    screen_sources._accepts_mega_selection_v6100 = True
    klass._html_video_sources = augmented_html
    klass.screen_sources = screen_sources
    LOG.info('V5.7.8 screen page discovery and direct MP4 buffering enabled')
