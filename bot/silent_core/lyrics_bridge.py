"""Safe extraction and matching for BEHANC lyrics (existing providers + LRCLIB).

An HTTP 200 is NOT proof of usable lyrics: parse contents and verify the song.
No lyrics are fabricated. Never log response bodies or tokens.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
import re
import time
import unicodedata
from urllib.parse import quote

import httpx

LOG = logging.getLogger('behanc.silent_core.lyrics')
BASE = 'https://lrclib.net'
MAX_RESPONSE = 240_000


def normalized(value: str) -> str:
    text = unicodedata.normalize('NFKD', str(value or '')).casefold()
    text = ''.join(c for c in text if unicodedata.category(c) != 'Mn')
    text = re.sub(r'\s*[\[(][^\])]*(?:official|audio|video|lyrics|visualizer|hd|4k|remaster(?:ed)?)[^\])]*[\])]\s*', ' ', text)
    text = re.sub(r'[^\w]+', ' ', text, flags=re.UNICODE)
    return ' '.join(text.split())


def verified(record: object, title: str, artist: str) -> bool:
    """Require a credible song + artist match (never pick the first search hit)."""
    if not isinstance(record, dict):
        return False
    song = normalized(record.get('trackName') or record.get('name') or '')
    expected = normalized(title)
    by = normalized(record.get('artistName', ''))
    singer = normalized(artist)
    if not all((song, expected, by, singer)):
        return False
    # Upload titles may have trailing version/feature information not present
    # in the lyrics catalog. Preserve a strong anchor; no arbitrary substring.
    def canonical(text):
        text=re.sub(r'\b(?:feat|ft|featuring|official|remastered|remaster|live)\b.*$', '', text).strip()
        return text
    if song != expected and canonical(song) != canonical(expected):
        return False
    if by == singer:
        return True
    split = re.split(r'\s*(?:,|&|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\band\b|\bx\b)\s*', singer)
    aliases = [normalized(x) for x in split if normalized(x)]
    # Accept a named contributing artist, never an unrelated label or uploader.
    return any(a == by or (len(a) >= 5 and len(by) >= 5 and
                           (a in by or by in a)) for a in aliases)


def _plain_from_synced(raw: str) -> str:
    lines = []
    for row in raw.replace('\r\n', '\n').split('\n'):
        line = re.sub(r'^\s*(?:\[(?:\d{1,2}:)?\d{1,2}:\d{2}(?:\.\d+)?\])+\s*', '', row)
        if line.strip():
            lines.append(line.rstrip())
    return '\n'.join(lines)


def extract_lyrics(payload: object, *, depth: int = 0) -> str | None:
    """Handle real local provider response shapes, including nested success JSON."""
    if depth > 4:
        return None
    if isinstance(payload, str):
        val = payload.strip()
        if not val or val in ('null', 'None'):
            return None
        # Timed LRC is supported; don't display timestamps in the final reply.
        if re.search(r'\[\d{1,2}:\d{2}(?:\.\d+)?\]', val):
            val = _plain_from_synced(val)
        if not val:
            return None
        return val[:3750].rsplit('\n', 1)[0].rstrip() + '\n…' if len(val) > 3800 else val
    if isinstance(payload, list):
        for entry in payload[:10]:
            text = extract_lyrics(entry, depth=depth+1)
            if text:
                return text
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get('status') is False or payload.get('success') is False:
        return None
    if payload.get('instrumental') is True:
        return 'Instrumental track. No vocal lyrics available.'
    for key in ('plainLyrics', 'syncedLyrics', 'lyrics', 'lyric', 'lyrics_text',
                'text', 'content', 'body', 'lines'):
        if key in payload:
            val = extract_lyrics(payload[key], depth=depth+1)
            if val:
                return val
    for key in ('result', 'data', 'payload', 'response'):
        if key in payload:
            val = extract_lyrics(payload[key], depth=depth+1)
            if val:
                return val
    return None


def clean_lyrics(record: dict) -> str | None:
    return extract_lyrics(record)


class LyricsLookup:
    """Bounded LRCLIB + lyrics.ovh fallback; no tokens, no fabricated text.

    Both remote providers have their own cap. A successful HTTP status without
    actual lyric text does not count as a match. Only one concurrent lookup
    per BEHANC process and a small short-lived cache.
    """
    def __init__(self):
        self._cache = OrderedDict()
        self._slots = asyncio.Semaphore(1)

    @staticmethod
    def _usable(text: str | None) -> str | None:
        if not isinstance(text, str):
            return None
        text = text.strip()
        if len(text) < 15 or not any(c.isalpha() for c in text):
            return None
        low = normalized(text)
        if low in ('lyrics not found', 'no lyrics found', 'lyrics unavailable',
                   'not available', 'no lyrics available'):
            return None
        return text[:3800]

    async def _lrclib(self, title: str, artist: str) -> str | None:
        try:
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                    timeout=httpx.Timeout(connect=4, read=7, write=4, pool=3),
                    limits=httpx.Limits(max_connections=1, max_keepalive_connections=1)) as client:
                requests = (
                    ('/api/get', {'track_name':title,'artist_name':artist}),
                    ('/api/search', {'track_name':title,'artist_name':artist}),
                )
                for endpoint, params in requests:
                    response=await client.get(BASE+endpoint,params=params,
                        headers={'User-Agent':'BEHANC-Lyrics/6.29.33 (https://github.com/nitreojs/tele)'})
                    if response.status_code==429:
                        LOG.warning('lyrics source=lrclib rate_limited')
                        return None
                    if response.status_code==404:
                        continue
                    if response.status_code!=200 or len(response.content)>MAX_RESPONSE:
                        LOG.info('lyrics source=lrclib status=%s',response.status_code)
                        continue
                    payload=response.json()
                    rows=payload if isinstance(payload,list) else [payload]
                    for record in rows[:20]:
                        if not verified(record,title,artist):
                            continue
                        text=self._usable(extract_lyrics(record))
                        if text:
                            LOG.info('lyrics source=lrclib matched endpoint=%s',endpoint)
                            return text
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, ValueError, TypeError, UnicodeError) as exc:
            LOG.info('lyrics source=lrclib error=%s',type(exc).__name__)
        return None

    async def _lyrics_ovh(self, title: str, artist: str) -> str | None:
        # The endpoint queries by exact artist/title; it does not provide
        # separately verified metadata, so do not use fuzzy matches here.
        url='https://api.lyrics.ovh/v1/'+quote(artist,safe='')+'/'+quote(title,safe='')
        try:
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                    timeout=httpx.Timeout(connect=4, read=8, write=4, pool=3),
                    limits=httpx.Limits(max_connections=1,max_keepalive_connections=1)) as client:
                response=await client.get(url)
                if response.status_code==404:
                    return None
                if response.status_code==429:
                    LOG.warning('lyrics source=lyrics_ovh rate_limited')
                    return None
                if response.status_code!=200 or len(response.content)>MAX_RESPONSE:
                    LOG.info('lyrics source=lyrics_ovh status=%s',response.status_code)
                    return None
                payload=response.json()
                if not isinstance(payload,dict):
                    return None
                text=self._usable(extract_lyrics({'lyrics': payload.get('lyrics')}))
                if text:
                    LOG.info('lyrics source=lyrics_ovh matched')
                return text
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, ValueError, TypeError, UnicodeError) as exc:
            LOG.info('lyrics source=lyrics_ovh error=%s',type(exc).__name__)
        return None

    async def get(self,title:str,artist:str,duration:int|None=None) -> str|None:
        title=str(title or '').strip()[:140]
        artist=str(artist or '').strip()[:120]
        if not title or not artist:
            return None
        key=(normalized(title),normalized(artist))
        now=time.monotonic()
        prior=self._cache.get(key)
        if prior is not None and now-prior[0]<(1800 if prior[1] else 45):
            self._cache.move_to_end(key)
            return prior[1]
        async with self._slots:
            prior=self._cache.get(key)
            if prior is not None and time.monotonic()-prior[0]<(1800 if prior[1] else 45):
                return prior[1]
            tasks={asyncio.create_task(self._lrclib(title,artist),name='lyrics_lrclib'),
                   asyncio.create_task(self._lyrics_ovh(title,artist),name='lyrics_ovh')}
            found=None
            try:
                async with asyncio.timeout(17):
                    while tasks:
                        done,pending=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
                        tasks=pending
                        for task in done:
                            try:
                                found=task.result()
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                LOG.warning('lyrics lookup task failed type=%s',type(exc).__name__)
                                continue
                            if found:
                                break
                        if found:
                            break
            except TimeoutError:
                LOG.info('lyrics provider aggregate timeout')
            finally:
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks,return_exceptions=True)
            self._cache[key]=(time.monotonic(),found)
            self._cache.move_to_end(key)
            while len(self._cache)>80:
                self._cache.popitem(last=False)
            if not found:
                LOG.info('lyrics no_matching_text artists_title_only=1')
            return found
