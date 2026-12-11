"""BEHANC 6.29.44: verified cover-bearing Telegraph song announcements.

This module only replaces the announcer adapter from 6.29.40. Voice, queue,
welcome, command routing, and Lyrics handler remain unchanged. No photo card,
no text-only substitute for an unavailable Telegraph article.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from urllib.parse import urlsplit

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import BadRequest

LOG = logging.getLogger('behanc.music.telegraph')
API = 'https://api.telegra.ph'
MUSIC_HOSTS = ('youtube.com', 'youtu.be', 'music.youtube.com', 'soundcloud.com',
               'open.spotify.com', 'music.apple.com', 'deezer.com', 'bandcamp.com')
COVER_KEYS = ('thumbnail', 'cover_url', 'thumb', 'thumbnail_url', 'thumb_url',
              'artwork_url', 'artwork', 'image_url', 'image', 'cover', 'cover_art',
              'album_art', 'album_cover', 'picture', 'pic', 'artworkUrl')


def _clean(value, limit=150):
    return ' '.join(str(value).split())[:limit] if isinstance(value, (str, int, float)) else ''


def _trusted_link(url):
    if not isinstance(url, str) or len(url) > 1500:
        return None
    try:
        p = urlsplit(url)
        host = (p.hostname or '').lower().rstrip('.')
        if (p.scheme != 'https' or p.username or p.password or
                p.port not in (None, 443)):
            return None
        return url if any(host == x or host.endswith('.' + x) for x in MUSIC_HOSTS) else None
    except ValueError:
        return None


def _cover_candidates(data, track):
    """Use native song metadata first; never invent an unrelated album image."""
    from .playcard import _trusted_cover_url
    out = []
    def add(value):
        if isinstance(value, dict):
            for key in ('url', 'src', 'large', 'original', 'medium', 'image'):
                if key in value:
                    add(value[key])
            return
        if isinstance(value, str):
            url = _trusted_cover_url(value)
            if url and url not in out:
                out.append(url)
    add(getattr(data, 'cover_url', None))
    for key in COVER_KEYS:
        add(getattr(track, key, None))
    direct_thumbnails = getattr(track, 'thumbnails', None)
    if isinstance(direct_thumbnails, (list, tuple)):
        for image in reversed(direct_thumbnails[:20]):
            add(image)
    for key in ('info', 'meta', 'metadata', 'raw', 'raw_info', 'yt_dlp_info'):
        obj = getattr(track, key, None)
        if isinstance(obj, dict):
            for field in COVER_KEYS:
                add(obj.get(field))
            thumbnails = obj.get('thumbnails')
            if isinstance(thumbnails, list):
                for image in reversed(thumbnails[:20]):
                    add(image)
    return out[:8]


async def _probe_image(client, url):
    """Bounded request checks publicly fetchable image; don't trust filenames."""
    try:
        async with client.stream('GET', url, headers={
            'Accept': 'image/jpeg,image/png,image/webp', 'Range': 'bytes=0-4095'
        }) as response:
            if response.status_code not in (200, 206):
                return False
            mime = response.headers.get('content-type', '').partition(';')[0].strip().lower()
            if mime not in ('image/jpeg', 'image/png', 'image/webp', 'application/octet-stream'):
                return False
            sample = bytearray()
            async for chunk in response.aiter_bytes(4096):
                sample.extend(chunk)
                if len(sample) >= 4096:
                    break
            head = bytes(sample)
            return (head.startswith(b'\xff\xd8\xff') or
                    head.startswith(b'\x89PNG\r\n\x1a\n') or
                    (head.startswith(b'RIFF') and head[8:12] == b'WEBP'))
    except (httpx.HTTPError, OSError, ValueError):
        return False


async def _soundcloud_art(client, track):
    """Public oEmbed fallback for SoundCloud tracks without artwork metadata."""
    from .playcard import _trusted_cover_url
    source = _trusted_link(getattr(track, 'url', None) or getattr(track, 'webpage_url', None))
    if not source:
        return None
    try:
        host = urlsplit(source).hostname or ''
        if host not in ('soundcloud.com', 'www.soundcloud.com', 'm.soundcloud.com'):
            return None
        response = await client.get('https://soundcloud.com/oembed', params={
            'format': 'json', 'url': source
        }, headers={'Accept': 'application/json'})
        if response.status_code != 200 or len(response.content) > 32_768:
            return None
        payload = response.json()
        if not isinstance(payload, dict):
            return None
        return _trusted_cover_url(payload.get('thumbnail_url'))
    except (httpx.HTTPError, OSError, ValueError, TypeError):
        return None


async def resolve_cover(client, data, track):
    # Probe at most four native image candidates concurrently. Network calls
    # stay bounded by the client's connection pool, and source ordering wins.
    candidates = _cover_candidates(data, track)[:4]
    if candidates:
        checks = await asyncio.gather(*(_probe_image(client, url) for url in candidates))
        for url, accepted in zip(candidates, checks):
            if accepted:
                return url
    fallback = await _soundcloud_art(client, track)
    if fallback and await _probe_image(client, fallback):
        return fallback
    return None


def build_nodes(track, data, duration, cover):
    """Every accepted Telegraph page starts with the real song artwork."""
    from .playcard import _trusted_cover_url
    url = _trusted_cover_url(cover)
    if not url:
        raise ValueError('song artwork unavailable')
    title = _clean(data.title, 160) or 'Unknown track'
    artist = _clean(data.artist, 120) or 'Unknown artist'
    nodes = [
        {'tag': 'figure', 'children': [
            {'tag': 'img', 'attrs': {'src': url}},
            {'tag': 'figcaption', 'children': ['BEHANC · Music']}
        ]},
        {'tag': 'h3', 'children': [title]},
        {'tag': 'p', 'children': [{'tag': 'strong', 'children': ['Artist · ']}, artist]},
        {'tag': 'hr'},
    ]
    for label, value in (
        ('Duration', duration), ('Album', getattr(track, 'album', None)),
        ('Genre', getattr(track, 'genre', None)),
        ('Source', getattr(track, 'source', None)),
    ):
        value = _clean(value, 120)
        if value:
            nodes.append({'tag': 'p', 'children': [
                {'tag': 'strong', 'children': [label + ' · ']}, value
            ]})
    original = _trusted_link(getattr(track, 'url', None) or getattr(track, 'webpage_url', None))
    if original:
        nodes.append({'tag': 'p', 'children': [{
            'tag': 'a', 'attrs': {'href': original}, 'children': ['Original source']
        }]})
    return nodes


def _has_cover(nodes):
    return (isinstance(nodes, list) and len(nodes) > 0 and
            isinstance(nodes[0], dict) and nodes[0].get('tag') == 'figure' and
            any(isinstance(node, dict) and node.get('tag') == 'img' and
                isinstance(node.get('attrs', {}).get('src'), str)
                for node in nodes[0].get('children', [])))


async def _create_page(announcer, track, data, duration):
    """Create only cover-bearing articles. No text-only page on remote errors."""
    from bot.behanc_musictools.telegraph import TelegraphCards
    directory = getattr(getattr(announcer.service, 'config', None), 'data_dir', None)
    if directory is None:
        LOG.warning('music telegraph skipped reason=no_data_dir')
        return None
    cards = getattr(announcer, '_music_telegraph_cards', None)
    if cards is None:
        cards = TelegraphCards(directory)
        announcer._music_telegraph_cards = cards
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(connect=3, read=5, write=5, pool=2),
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=1)) as client:
            cover = await resolve_cover(client, data, track)
            if not cover:
                LOG.warning('music telegraph skipped reason=cover_unavailable source=%s',
                            _clean(getattr(track, 'source', None), 32))
                return None
            nodes = build_nodes(track, data, duration, cover)
            token = await cards._account(client)
            if not token:
                LOG.warning('music telegraph skipped reason=account_unavailable')
                return None
            title = (_clean(data.title, 115) + ' · ' + _clean(data.artist, 95)).strip(' ·')
            response = await client.post(API + '/createPage', data={
                'access_token': token, 'title': (title or 'BEHANC Music')[:220],
                'author_name': 'BEHANC', 'content': json.dumps(nodes, ensure_ascii=False),
                'return_content': 'true',
            })
            response.raise_for_status()
            if len(response.content) > 90_000:
                return None
            payload = response.json()
            if not isinstance(payload, dict) or not payload.get('ok'):
                LOG.warning('music telegraph create failed kind=api_rejected')
                return None
            result = payload.get('result') or {}
            link = result.get('url')
            if not isinstance(link, str) or not re.fullmatch(
                    r'https://telegra\.ph/[A-Za-z0-9_%./-]{1,280}', link):
                LOG.warning('music telegraph create failed kind=invalid_page_url')
                return None
            content = result.get('content')
            if content is not None and not _has_cover(content):
                LOG.warning('music telegraph create failed kind=cover_not_persisted')
                return None
            LOG.info('music telegraph page created artwork=yes')
            return link
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError) as exc:
        LOG.warning('music telegraph create failed kind=%s', type(exc).__name__)
        return None


async def _send_page(bot, chat_id, link, keyboard):
    """Send only a real Telegraph article preview, never title-only fallback.

    The Telegram client decides how large the preview appears. The linked note
    is deliberately tiny while the article itself contains the full artwork.
    """
    if not re.fullmatch(r'https://telegra\.ph/[A-Za-z0-9_%./-]{1,280}', link):
        raise ValueError('invalid Telegraph URL')
    label = '<a href="' + html.escape(link, quote=True) + '">♫</a>'
    return await bot.send_message(
        chat_id=chat_id, text=label, parse_mode='HTML',
        link_preview_options=LinkPreviewOptions(
            url=link, prefer_large_media=True, show_above_text=True,
        ), reply_markup=keyboard, read_timeout=22, write_timeout=22,
        connect_timeout=8,
    )


# MG47_PLAY_EPOCH: reliable visible fallback when Telegraph cannot publish.
async def _mg47_send_fallback(bot, chat_id, data, duration, page, keyboard):
    import html
    title = html.escape(_clean(data.title, 140) or 'Unknown track')
    artist = html.escape(_clean(data.artist, 110) or 'Unknown artist')
    duration = html.escape(_clean(duration, 20))
    text = '<b>Music · Now playing</b>\n' + title + '\n' + artist
    if duration:
        text += '\nDuration: ' + duration
    if page:
        text += '\nTelegraph: ' + html.escape(page)
    return await bot.send_message(chat_id=chat_id, text=text, parse_mode='HTML',
                                  reply_markup=keyboard, read_timeout=22,
                                  write_timeout=22, connect_timeout=8)


async def announce_music(announcer, track):
    """Compatible with the v6.29.40 PlayCardAnnouncer and Lyrics registry."""
    from .playcard import _song_from_track, _clock, CB_PREFIX
    music = getattr(announcer.service, 'music', None)
    if music is None or getattr(music, 'current', track) is not track:
        return None
    chat_id = getattr(music, 'chat_id', None)
    if not chat_id:
        return None
    locks = getattr(announcer, '_telegraph_announce_locks', None)
    if locks is None:
        locks = {}
        announcer._telegraph_announce_locks = locks
    lock = locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        if getattr(music, 'current', track) is not track:
            return None
        LOG.info('music route=telegraph v=6.29.44 state=%s', _clean(getattr(music, 'state', ''), 20))
        data = _song_from_track(music, track)
        duration = _clock(data.duration_seconds) if data.duration_seconds is not None else ''
        cache = getattr(announcer, '_telegraph_page_cache', None)
        if cache is None:
            cache = OrderedDict()
            announcer._telegraph_page_cache = cache
        key = (_clean(data.title, 160), _clean(data.artist, 120), data.cover_url)
        saved = cache.get(key)
        if saved and time.monotonic() - saved[0] < 3600:
            page = saved[1]
            cache.move_to_end(key)
        else:
            page = await _create_page(announcer, track, data, duration)
            if page:
                cache[key] = (time.monotonic(), page)
                while len(cache) > 20:
                    cache.popitem(last=False)
        if not page:
            LOG.warning('MG47 Telegraph page unavailable: send one visible music notice instead')
        if getattr(music, 'current', track) is not track or getattr(music, '_request_skip', False):
            return None
        ident = secrets.token_hex(5)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton('Lyrics', callback_data=CB_PREFIX + ident, style='primary')
        ]])
        # No retry on ambiguous network failure; delivery may have succeeded.
        try:
            if page:
                try:
                    sent = await _send_page(announcer.app.bot, chat_id, page, keyboard)
                except BadRequest as exc:
                    # BadRequest is a confirmed rejection. Timeouts are ambiguous
                    # and must NOT cause a second send (potential duplicate).
                    LOG.warning('MG47 Telegraph preview rejected kind=%s; using link fallback', type(exc).__name__)
                    sent = await _mg47_send_fallback(announcer.app.bot, chat_id, data, duration, page, keyboard)
            else:
                sent = await _mg47_send_fallback(announcer.app.bot, chat_id, data, duration, None, keyboard)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('MG47 music announcement delivery failed kind=%s', type(exc).__name__)
            return None
        if getattr(music, 'current', track) is not track or getattr(music, '_request_skip', False):
            try:
                await sent.delete()
            except Exception as exc:
                LOG.warning('MG47 stale Telegram notice delete failed kind=%s', type(exc).__name__)
            return None
        announcer._records[ident] = (chat_id, sent.message_id, track, time.monotonic())
        while len(announcer._records) > 40:
            announcer._records.popitem(last=False)
        announcer._history[ident] = {
            'chat': chat_id, 'message': sent.message_id, 'title': data.title,
            'artist': data.artist, 'duration': data.duration_seconds, 'created': time.time(),
        }
        announcer._save_state()
        try:
            if getattr(music, 'current', track) is track and not getattr(music, '_request_skip', False):
                await announcer._pin_card(chat_id, sent.message_id)
        except Exception as exc:
            LOG.warning('music telegraph pin failed kind=%s', type(exc).__name__)
        LOG.info('MG47 music notice sent chat=%s message=%s page=%s route=6.29.47',
                 chat_id, sent.message_id, bool(page))
        return sent
