"""What members see for a playing track: the Telegraph page and the message above it.

Page: cover, then "artist · 4:03", who asked, the source link and the next song. The page
title is the song and the byline its artist, so neither is printed twice. Publishing runs
beside playback and a failure only means the message keeps the source link.
"""
from __future__ import annotations
import asyncio
import json
import logging
import re
import time
from html import escape
from urllib.parse import urlsplit

from telegram import LinkPreviewOptions

from .ui.text import Raw, dur, now_playing, track as track_line
from .xp.telegraph_manager import node

LOG = logging.getLogger('media_guard.music.telegraph')
_DECOR = re.compile(r'\s*[\[(](?:official|lyrics?|audio|video|visuali[sz]er|4k|hd|hq|mv|music video|clipe)'
                    r'\b[^\])]*[\])]', re.I)
_CHANNEL = re.compile(r'\s*[-\u2013]\s*topic$|(?<=\w)vevo$', re.I)
_NO_ARTIST = ('', 'unknown', 'unknown artist', 'youtube', 'soundcloud')


def names(track):
    """(title, artist) without the uploader's decorations; artist is '' when unknown."""
    raw = ' '.join(str(getattr(track, 'title', '') or '').split())
    title = _DECOR.sub('', raw).strip(' -|') or raw or 'unknown track'
    artist = ' '.join(str(getattr(track, 'artist', '') or '').split())
    artist = _CHANNEL.sub('', artist).strip() or artist
    if artist.lower() in _NO_ARTIST:
        artist = ''
    for dash in (' - ', ' \u2013 ', ' \u2014 '):
        if artist and title.lower().startswith(artist.lower() + dash) and title[len(artist) + 3:].strip():
            title = title[len(artist) + 3:].strip()
    return title[:160], artist[:110]


def seconds(track):
    try:
        return max(0, int(float(getattr(track, 'duration', 0) or 0)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _https(url):
    try:
        parts = urlsplit(url if isinstance(url, str) else '')
        return parts.scheme == 'https' and bool(parts.hostname) and not parts.username and len(url) <= 1000
    except ValueError:
        return False


def page(track, cover, requester='', up_next=None):
    """createPage fields for one track (everything but the token)."""
    title, artist = names(track)
    length = seconds(track)
    link = track.url if _https(getattr(track, 'url', '')) else ''
    body = []
    if _https(cover):
        body.append(node('figure', node('img', src=cover)))
    facts = ' · '.join(x for x in (artist, dur(length) if length else '') if x)
    if facts:
        body.append(node('p', node('strong', facts)))
    if requester:
        body.append(node('p', f'asked by {str(requester)[:64]}'))
    if link:
        body.append(node('p', node('a', f'open on {str(track.source or "the source")[:40]}', href=link)))
    if up_next is not None:
        song, by = names(up_next)
        body.extend([node('h4', 'next up'), node('p', song + (f' by {by}' if by else ''))])
    data = {'title': title, 'content': json.dumps(body or [node('p', title)], ensure_ascii=False)}
    if artist:
        data['author_name'] = artist
        if link:
            data['author_url'] = link
    return data


def message(track, link, requester='', up_next=None):
    """HTML of the now-playing message; the song name carries the previewed link."""
    title, artist = names(track)
    linked = Raw(f'<a href="{escape(link, quote=True)}">{escape(title, quote=False)}</a>')
    return now_playing(linked, artist, length=seconds(track) or None, requester=requester or None,
                       up_next=track_line(*names(up_next)) if up_next is not None else None)


class MusicTelegraph:
    def __init__(self, service):
        self.service = service
        self.lock = asyncio.Lock()
        self.last_publish = 0.0

    async def announce(self, track):
        """Plain announcer; behanc_v62864 replaces it with the live card when installed."""
        async with self.lock:
            pub = self.service.xp.publisher
            pause = max(0, 2.5 - (time.monotonic() - self.last_publish))
            if pause:
                await asyncio.sleep(pause)
            self.last_publish = time.monotonic()
            try:
                data = {'access_token': await pub.access_token(), 'return_content': 'false',
                        **page(track, track.thumbnail)}
                link = (await asyncio.wait_for(pub.request('createPage', data), timeout=30))['url']
                if not link.startswith('https://telegra.ph/'):
                    raise RuntimeError('untrusted telegraph URL')
                sent = await self.service.bot.send_message(
                    self.service.voice.cfg.chat_id, message(track, link), parse_mode='HTML',
                    link_preview_options=LinkPreviewOptions(is_disabled=False, url=link, prefer_large_media=True,
                                                            show_above_text=True))
                pins = getattr(self.service, 'mg99_pin', None)
                if pins is not None and hasattr(pins, 'note_music_telegraph'):
                    await pins.note_music_telegraph(track, sent)
            except Exception as exc:
                LOG.info('Music Telegraph unavailable | category=%s', type(exc).__name__)
