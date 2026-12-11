"""BEHANC Music /play + /music NAME resolution v6.28.34 (v33 features preserved).

A named search resolves to a canonical public webpage and a checked Track
before the existing enqueue/send pipeline. The selected Track is injected into
only the current asyncio context. Original URL requests use the previous path.
No unsafe host is approved; no /screen, native voice driver, or yt-dlp downloader
is modified. Search results are untrusted metadata, not URLs for arbitrary fetch.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import replace
import json
import logging
import math
import os
import re
import time
from types import MethodType
from urllib.parse import parse_qs, urlsplit

LOG = logging.getLogger('media_guard.music.route33')
_YT = frozenset(('youtube.com', 'www.youtube.com', 'music.youtube.com', 'm.youtube.com', 'youtu.be'))
_SC = frozenset(('soundcloud.com', 'www.soundcloud.com', 'm.soundcloud.com', 'on.soundcloud.com'))
_ID = re.compile(r'[A-Za-z0-9_-]{11}\Z')
_CUR = ContextVar('mg33_selected_track', default=None)
_CACHE = OrderedDict()
_JOBS = {}
_GUARD = asyncio.Lock()
_LIMIT = asyncio.Semaphore(2)
_MAX_JSON = 2_300_000


def _setting(name, default, low, high):
    try:
        return max(low, min(high, int(os.environ.get(name, default))))
    except (ValueError, TypeError):
        return default


def classify_query(value):
    """Treat 'Artist: Song' as name; reject apparent non-HTTPS URLs."""
    from .music_media import MusicError, source_query
    if not isinstance(value, str):
        raise MusicError('Informe o nome ou a URL pública da música.')
    text = value.strip()
    if not text or len(text) > 240 or any(c in text for c in ('\x00', '\r', '\n')):
        raise MusicError('Use até 240 caracteres, sem quebras de linha.')
    explicit = (bool(re.match(r'^[A-Za-z][\w+.-]*://', text)) or
                text.startswith('//') or
                text.lower().startswith(('https:', 'http:', 'ftp:', 'file:', 'data:',
                                         'javascript:', 'www.', 'youtube.', 'soundcloud.')))
    if explicit:
        return False, source_query(text)
    return True, text


def _page(raw, provider):
    """Canonical page only. Never copy media-CDN or arbitrary extracted URLs."""
    from .music_media import safe_meta_url
    if not isinstance(raw, str) or not raw.startswith('https://'):
        return None
    try:
        p = urlsplit(raw)
        host = (p.hostname or '').lower()
        allow = _YT if provider == 'YouTube' else _SC
        if host not in allow or p.username or p.password or p.port not in (None, 443):
            return None
        if provider == 'YouTube':
            if host == 'youtu.be':
                code = p.path.strip('/').split('/')[0]
            elif p.path.startswith(('/shorts/', '/live/')):
                code = p.path.strip('/').split('/')[1]
            else:
                code = parse_qs(p.query).get('v', [''])[0]
            if not _ID.fullmatch(code):
                return None
            result = 'https://www.youtube.com/watch?v=' + code
        else:
            # A real SoundCloud track/short-link, not a raw CDN or API URL.
            if host == 'on.soundcloud.com':
                if not p.path.strip('/'):
                    return None
            elif not re.fullmatch(r'/[^/]+/[^/]+/?', p.path):
                return None
            result = raw
        return safe_meta_url(result)
    except (ValueError, TypeError, IndexError):
        return None


def candidate_page(row, provider):
    if not isinstance(row, dict):
        return None
    ie = str(row.get('ie_key') or row.get('extractor_key') or row.get('extractor') or '').lower()
    if provider == 'YouTube' and ie and 'youtube' not in ie and ie not in ('url', 'generic'):
        return None
    if provider == 'SoundCloud' and ie and 'soundcloud' not in ie and ie not in ('url', 'generic'):
        return None
    if provider == 'YouTube':
        for field in ('id', 'url'):
            candidate = row.get(field)
            if isinstance(candidate, str) and _ID.fullmatch(candidate):
                return _page('https://www.youtube.com/watch?v=' + candidate, provider)
    for key in ('webpage_url', 'original_url', 'url'):
        candidate = _page(row.get(key), provider)
        if candidate:
            return candidate
    return None


def _parse(raw):
    if not isinstance(raw, (bytes, str)) or len(raw) > _MAX_JSON:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, UnicodeDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    entries = data.get('entries')
    values = entries if isinstance(entries, list) else [data]
    return [x for x in values[:15] if isinstance(x, dict)]


def _duration(rec, max_duration):
    try:
        sec = float(rec.get('duration'))
        if not math.isfinite(sec) or sec < 1 or sec > max_duration:
            return 0
        return int(sec)
    except (ValueError, OverflowError, TypeError):
        return 0


def _track(rec, page, provider, requester, max_duration):
    from .music_media import Track
    from .web import public_url
    sec = _duration(rec, max_duration)
    if not sec or rec.get('is_live') is True or rec.get('live_status') in ('is_live', 'is_upcoming'):
        return None
    title = str(rec.get('track') or rec.get('title') or '').strip()[:160]
    if not title:
        return None
    artist = str(rec.get('artist') or rec.get('uploader') or rec.get('channel') or
                 rec.get('creator') or 'Artista desconhecido').strip()[:110]
    thumb = rec.get('thumbnail') or ''
    if not isinstance(thumb, str) or not public_url(thumb):
        thumb = ''
    return Track(title, artist, sec, page, thumb, provider, requester)


def _rank(entries, query, provider):
    terms = set(re.findall(r'\w+', query.casefold(), re.UNICODE))
    candidates = []
    used = set()
    for index, rec in enumerate(entries):
        page = candidate_page(rec, provider)
        if not page or page in used or rec.get('live_status') in ('is_live', 'is_upcoming'):
            continue
        used.add(page)
        words = str(rec.get('track') or rec.get('title') or '') + ' ' + str(rec.get('artist') or rec.get('uploader') or '')
        match = len(terms & set(re.findall(r'\w+', words.casefold(), re.UNICODE)))
        candidates.append((-match, index, rec, page))
    candidates.sort(key=lambda row: (row[0], row[1]))
    return [(rec, page) for _, _, rec, page in candidates]


async def _invoke(args, seconds):
    # MG34: isolated LOW-PRIORITY metadata process. The native call stream
    # retains normal scheduling priority while a second user searches.
    from .music_background_lookup_v62834 import metadata_command
    seconds = max(3, min(30, int(seconds)))
    return await asyncio.wait_for(metadata_command(args, timeout=seconds), timeout=seconds + 2)


async def _details(page, provider, requester, max_duration, timeout):
    # Keep original page URL; yt-dlp detailed metadata may expose an internal
    # CDN in original_url or url which must NOT be fed to MusicMedia.download.
    raw = await _invoke(['--ignore-config', '--no-playlist', '--dump-single-json',
        '--skip-download', '--socket-timeout', '7', '--retries', '0', '--', page], timeout)
    for rec in _parse(raw):
        t = _track(rec, page, provider, requester, max_duration)
        if t:
            return t
    return None


async def _discover(query, requester, max_duration):
    from .music_media import MusicError
    errors = []
    deadline = time.monotonic() + _setting('MG33_NAME_TOTAL_BUDGET', 34, 20, 55)
    for provider, prefix, seconds in (
        ('YouTube', 'ytsearch6:', 14), ('SoundCloud', 'scsearch5:', 12)):
        remaining = deadline - time.monotonic()
        if remaining < 3:
            break
        try:
            raw = await _invoke(['--ignore-config', '--flat-playlist', '--dump-single-json',
                '--skip-download', '--socket-timeout', '7', '--retries', '0',
                '--', prefix + query], min(seconds, remaining - 1))
            ranked = _rank(_parse(raw), query, provider)
            if not ranked:
                errors.append(provider + ':no_public_page')
                continue
            ready = []
            pending = []
            for rec, page in ranked[:8]:
                track = _track(rec, page, provider, requester, max_duration)
                if track:
                    ready.append(track)
                elif _duration(rec, 10**8) == 0:
                    pending.append((rec, page))
            if ready:
                LOG.info('MG33 SEARCH | command=both | provider=%s | flat_duration=1 | candidates=%d',
                         provider, len(ready))
                return ready[:4]
            # Flat metadata might lack duration; only examine a few canonical pages.
            for _, page in pending[:3]:
                remaining = deadline - time.monotonic()
                if remaining < 4:
                    break
                try:
                    result = await _details(page, provider, requester, max_duration,
                                            min(11, remaining - 1))
                    if result:
                        LOG.info('MG33 SEARCH | command=both | provider=%s | detailed=1', provider)
                        return [result]
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    errors.append(provider + ':detail_' + type(exc).__name__)
            errors.append(provider + ':no_eligible_duration')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            errors.append(provider + ':' + str(getattr(exc, 'code', type(exc).__name__))[:32])
            LOG.warning('MG33 SEARCH | provider=%s | error=%s', provider, errors[-1])
    LOG.warning('MG33 SEARCH | failed | causes=%s', ','.join(errors[:8])[:175])
    raise MusicError('Não encontrei uma faixa pública reproduzível por esse nome. A fonte pode estar indisponível; consulte /musicdiag e os registros MG33.')


async def find_tracks(query, requester, max_duration):
    """Coalesce concurrent identical names; cache immutable requester-agnostic tracks."""
    key = (query.strip().casefold(), int(max_duration))
    cached = _CACHE.get(key)
    if cached and cached[0] > time.monotonic():
        _CACHE.move_to_end(key)
        return [replace(item, requester=requester) for item in cached[1]]
    async with _GUARD:
        job = _JOBS.get(key)
        if job is None or job.done():
            async def work():
                async with _LIMIT:
                    result = await _discover(query, 0, max_duration)
                _CACHE[key] = (time.monotonic() + 240, tuple(result))
                _CACHE.move_to_end(key)
                while len(_CACHE) > 48:
                    _CACHE.popitem(last=False)
                return result
            job = asyncio.create_task(work(), name='mg33_name_lookup')
            _JOBS[key] = job
            def done(task):
                if _JOBS.get(key) is task:
                    _JOBS.pop(key, None)
                if not task.cancelled():
                    try:
                        task.exception()
                    except BaseException:
                        pass
            job.add_done_callback(done)
    return [replace(item, requester=requester) for item in await asyncio.shield(job)]


def _bind_music(music):
    """Instance-level wrapper, after previous class-level MusicMedia wrappers."""
    media = music.media
    if getattr(media, '_mg33_context_bound', False):
        return
    original = media.lookup

    async def lookup(self, query, requester=0):
        selected = _CUR.get()
        if selected is not None and isinstance(query, str) and query == selected.url:
            # URL is validated again before bypassing lookup; no untrusted URL.
            from .music_media import safe_meta_url
            safe_meta_url(query)
            LOG.info('MG33 LOOKUP | context=verified_named_track | provider=%s', selected.source)
            return replace(selected, requester=requester)
        return await original(query, requester)

    media.lookup = MethodType(lookup, media)
    media._mg33_context_bound = True


async def play(music, query, requester, chat_id, enqueue_compatible):
    from .music_media import MusicError
    named, text = classify_query(query)
    if not named:
        LOG.info('MG33 ROUTE | command=play | mode=url | original=1')
        return await enqueue_compatible(music, text, requester, chat_id)
    _bind_music(music)
    candidates = await find_tracks(text, requester, music.media.max_duration)
    last = None
    for index, track in enumerate(candidates[:3], 1):
        token = _CUR.set(track)
        try:
            LOG.info('MG33 ROUTE | command=play | mode=name | candidate=%d', index)
            return await enqueue_compatible(music, track.url, requester, chat_id)
        except MusicError as exc:
            last = exc
            LOG.warning('MG33 ROUTE | command=play | rejected=%s', type(exc).__name__)
        finally:
            _CUR.reset(token)
    raise last or MusicError('Nenhuma faixa encontrada pôde entrar na fila.')


async def music(music, query, requester, chat_id, *, progress=None):
    named, text = classify_query(query)
    if not named:
        LOG.info('MG33 ROUTE | command=music | mode=url | original=1')
        return await music.send_audio(text, requester, chat_id, progress=progress)
    _bind_music(music)
    candidates = await find_tracks(text, requester, music.media.max_duration)
    # /music starts an upload/download: never retry after partial sending.
    track = candidates[0]
    token = _CUR.set(track)
    try:
        LOG.info('MG33 ROUTE | command=music | mode=name | candidate=1')
        return await music.send_audio(track.url, requester, chat_id, progress=progress)
    finally:
        _CUR.reset(token)
