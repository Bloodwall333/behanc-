"""SoundCloud set routing; bounded metadata, ordered atomic queue, no audio RPC."""
from __future__ import annotations
import asyncio
import json
import logging
import math
import re
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

LOG = logging.getLogger('media_guard.soundcloud40')
HOSTS = {'soundcloud.com', 'www.soundcloud.com', 'm.soundcloud.com'}
SLUG = r'[A-Za-z0-9_-]+'


def request_url(value):
    if not isinstance(value, str) or len(value) > 240:
        return False
    try:
        p = urlsplit(value)
        if p.scheme != 'https' or p.username or p.password or p.port not in (None, 443):
            return False
        host = (p.hostname or '').lower()
        return bool((host in HOSTS and re.fullmatch('/'+SLUG+'/sets/'+SLUG+'/?', p.path))
                    or (host == 'on.soundcloud.com' and re.fullmatch('/'+SLUG+'/?', p.path)))
    except ValueError:
        return False


def track_page(value):
    if not isinstance(value, str):
        return None
    try:
        p = urlsplit(value)
        if (p.scheme != 'https' or (p.hostname or '').lower() not in HOSTS or
            p.username or p.password or p.port not in (None, 443) or
            not re.fullmatch('/'+SLUG+'/'+SLUG+'/?', p.path)):
            return None
        if p.path.strip('/').split('/')[1] in {'sets', 'likes', 'tracks', 'reposts', 'albums'}:
            return None
        from .music_media import safe_meta_url
        return safe_meta_url('https://soundcloud.com'+p.path.rstrip('/'))
    except (ValueError, TypeError):
        return None


def to_track(row, requester, maximum):
    from .music_media import Track
    from .web import public_url
    if not isinstance(row, dict) or row.get('is_live') or row.get('availability') in (
            'private', 'premium_only', 'subscriber_only', 'needs_auth'):
        return None
    page = next((p for key in ('webpage_url', 'permalink_url', 'original_url', 'url')
                 if (p := track_page(row.get(key)))), None)
    try:
        seconds = float(row.get('duration') or 0)
        if not math.isfinite(seconds) or not 1 <= seconds <= maximum:
            return None
    except (ValueError, TypeError, OverflowError):
        return None
    title = str(row.get('track') or row.get('title') or '').strip()[:160]
    if not page or not title:
        return None
    artist = str(row.get('artist') or row.get('uploader') or row.get('creator') or 'SoundCloud')[:110]
    thumb = row.get('thumbnail') or ''
    if not isinstance(thumb, str) or not public_url(thumb):
        thumb = ''
    return Track(title, artist, int(seconds), page, thumb, 'SoundCloud', requester)


def _check(music, chat_id):
    from .music_media import MusicError
    music.check_group(chat_id, voice=True)
    if getattr(music.s, 'screen', None) and music.s.screen.busy:
        raise MusicError('Há uma transmissão /screen ativa. Use /screen stop antes.')


def _capacity(music, requester):
    return max(0, min(8, 15-len(music.queue),
        3-sum(t.requester == requester for t in music.queue)))


async def enqueue(music, url, requester, chat_id):
    from .music_media import MusicError
    from .media_process_v62840 import metadata
    from .media_runtime_v62840 import setting
    _check(music, chat_id)
    async with music.lock:
        capacity = _capacity(music, requester)
    if not capacity:
        raise MusicError('Fila lotada ou limite de três faixas pendentes por solicitante.')
    started = time.monotonic()
    # Metadata worker resolves SoundCloud API IDs to canonical public webpages.
    # Only requester capacity is detailed, never the entire playlist.
    try:
        raw = await metadata(url, limit=capacity, maximum=music.media.max_duration,
            timeout=setting('MG40_SOUNDCLOUD_SECONDS', 30, 10, 60))
        data = json.loads(raw)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        LOG.warning('MG40 playlist inventory failed | error=%s', type(exc).__name__)
        raise MusicError('A playlist do SoundCloud não respondeu ou está indisponível. Nenhuma faixa foi adicionada.') from None
    if not isinstance(data, dict) or not isinstance(data.get('entries'), list):
        raise MusicError('O SoundCloud não retornou uma lista de faixas válida.')
    valid = []
    seen = set()
    for row in data['entries'][:8]:
        track = to_track(row, requester, music.media.max_duration)
        if track and track.url not in seen:
            seen.add(track.url)
            valid.append(track)
    if not valid:
        raise MusicError('Nenhuma faixa pública compatível foi encontrada nessa playlist do SoundCloud.')
    await music.s.db.ensure_group(chat_id)
    async with music.lock:
        # Network metadata is never awaited while holding the music queue lock.
        _check(music, chat_id)
        add = valid[:_capacity(music, requester)]
        if not add:
            raise MusicError('A fila foi preenchida enquanto a playlist era consultada.')
        owner = getattr(music.s, 'call_owner', None)
        if owner:
            music._lease_generation = await owner.claim('music')
        position = len(music.queue)+(1 if music.current else 0)+1
        music.queue.extend(add)
    title = str(data.get('title') or 'SoundCloud')[:110]
    LOG.info('MG40 playlist | added=%d | limit=%d | elapsed_ms=%d | active_stream=preserved',
             len(add), capacity, int((time.monotonic()-started)*1000))
    # Summary is only a handler response; actual queue contains Track objects.
    return SimpleNamespace(title=f'{title} | {len(add)} faixa(s) adicionada(s)',
        artist='SoundCloud · limite de 3 pendentes por solicitante',
        source='SoundCloud playlist' if data.get('collection') else 'SoundCloud', duration=0), position
