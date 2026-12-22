"""One place that understands pasted YouTube / SoundCloud links.

clean() turns whatever was pasted (no scheme, http://, share parameters, a link
inside a sentence) into the canonical HTTPS page; describe() reads its title,
author and cover from the provider's oEmbed endpoint: one small request instead
of a whole yt-dlp process.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from urllib.parse import parse_qs, quote, urlencode, urlsplit

LOG = logging.getLogger('media_guard.music.links')
_FIND = re.compile(
    r'(?<![\w.@/:%-])(?:https?://)?((?:[a-z0-9-]+\.)*(?:youtube(?:-nocookie)?\.com|youtu\.be|soundcloud\.com))'
    r'(?::443)?(/[^\s<>"\'`|\\]+)', re.I)
_YT = frozenset({'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com',
                 'youtu.be', 'www.youtu.be', 'youtube-nocookie.com', 'www.youtube-nocookie.com'})
_SC = frozenset({'soundcloud.com', 'www.soundcloud.com', 'm.soundcloud.com'})
_ID = re.compile(r'[A-Za-z0-9_-]{11}')
_LIST = re.compile(r'[A-Za-z0-9_-]{2,180}')
_SLUG = re.compile(r'[A-Za-z0-9_.-]{1,160}')
_SECRET = re.compile(r's-[A-Za-z0-9_-]{4,120}')
_NOT_TRACKS = frozenset({'sets', 'albums', 'likes', 'tracks', 'reposts', 'spotlight', 'comments',
                         'followers', 'following', 'popular-tracks', 'recommended'})
_NOT_USERS = frozenset({'discover', 'stations', 'playlists', 'search', 'you', 'charts', 'oembed'})


def _youtube(host, path, query):
    parts = [p for p in path.split('/') if p]
    args = parse_qs(query)
    if host in ('youtu.be', 'www.youtu.be'):
        video = parts[0] if parts else ''
    elif parts[:1] == ['watch']:
        video = (args.get('v') or [''])[0]
    elif len(parts) >= 2 and parts[0] in ('shorts', 'live', 'embed', 'v', 'e'):
        video = parts[1]
    elif parts == ['playlist']:
        video = ''
    else:
        return None
    playlist = (args.get('list') or [''])[0]
    playlist = playlist if _LIST.fullmatch(playlist) else ''
    if video and not _ID.fullmatch(video):
        return None
    if video:
        return f'https://www.youtube.com/watch?v={video}' + (f'&list={playlist}' if playlist else '')
    return f'https://www.youtube.com/playlist?list={playlist}' if playlist else None


def _soundcloud(host, path, query):
    parts = [p for p in path.split('/') if p]
    if not parts or not all(_SLUG.fullmatch(p) for p in parts):
        return None
    if host == 'on.soundcloud.com':
        return 'https://on.soundcloud.com/' + parts[0] if len(parts) == 1 else None
    if host not in _SC or parts[0].lower() in _NOT_USERS:
        return None
    playlist = len(parts) in (3, 4) and parts[1].lower() == 'sets'
    single = len(parts) in (2, 3) and parts[1].lower() not in _NOT_TRACKS
    if not (playlist or single):
        return None
    if len(parts) == (4 if playlist else 3) and not _SECRET.fullmatch(parts[-1]):
        return None
    secret = (parse_qs(query).get('secret_token') or [''])[0]
    return ('https://soundcloud.com/' + '/'.join(parts)
            + ('?' + urlencode({'secret_token': secret}) if _SECRET.fullmatch(secret) else ''))


def canonical(text):
    """Canonical HTTPS page of the first supported link in the text, or None."""
    if not isinstance(text, str) or len(text) > 4096:
        return None
    for found in _FIND.finditer(text):
        host = found.group(1).lower()
        path, _, query = found.group(2).partition('#')[0].rstrip('.,;:!?)]}*').partition('?')
        page = (_youtube if host in _YT else _soundcloud)(host, path, query)
        if page:
            return page
    return None


def clean(text):
    """The canonical link when there is one, the text untouched otherwise."""
    return canonical(text) or text


def track_page(text):
    """Like canonical(), but only for one single track (never a list or short link)."""
    page = canonical(text)
    if not page:
        return None
    parsed = urlsplit(page)
    if parsed.hostname == 'www.youtube.com':
        return page.split('&list=')[0] if parsed.path == '/watch' else None
    return None if parsed.hostname == 'on.soundcloud.com' or '/sets/' in parsed.path else page


async def describe(web, url, requester=0, *, timeout=12):
    """Track with unknown duration (0) from oEmbed, or None: the caller falls back."""
    from .music_media import Track
    from .web import public_url
    page = track_page(url)
    if not page or web is None:
        return None
    youtube = 'youtube.com' in urlsplit(page).hostname
    endpoint = ('https://www.youtube.com/oembed?format=json&url=' if youtube
                else 'https://soundcloud.com/oembed?format=json&url=') + quote(page, safe='')
    try:
        async with asyncio.timeout(timeout):
            raw, _, _ = await web.bytes(endpoint, limit=65_536)
        info = json.loads(raw)
        title = str(info.get('title') or '').strip()
        artist = str(info.get('author_name') or '').strip()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        LOG.info('LINK | oembed unavailable (%s), using the full lookup', type(exc).__name__)
        return None
    if not title:
        return None
    if youtube:
        artist = artist.removesuffix(' - Topic')
        cover = f'https://i.ytimg.com/vi/{page[-11:]}/hqdefault.jpg'
    else:
        if artist:  # SoundCloud answers "Song by Artist"
            title = title.removesuffix(' by ' + artist) or title
        cover = info.get('thumbnail_url')
        cover = cover if isinstance(cover, str) and public_url(cover) else ''
    return Track(title[:160], artist[:110] or 'Unknown artist', 0, page, cover,
                 'YouTube' if youtube else 'SoundCloud', requester)
