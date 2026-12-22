"""BEHANC 6.28.98 -- bounded, allowlisted short SoundCloud redirect resolver.

Only expands https://on.soundcloud.com/<token> to a verified SoundCloud
track or set. Never downloads or fetches redirected media; returns a canonical
public webpage to the existing MusicMedia.lookup implementation.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from urllib.parse import urljoin, urlsplit, urlencode, parse_qs

LOG = logging.getLogger('behanc.music.soundcloud98')
_SHORT = re.compile(r'/[A-Za-z0-9_-]{6,128}/?\Z')
_SLUG = re.compile(r'[A-Za-z0-9_.-]{1,120}\Z')
_SAFE_HOSTS = frozenset({'on.soundcloud.com','soundcloud.com','www.soundcloud.com','m.soundcloud.com'})
_REDIRECT = frozenset({301,302,303,307,308})
_CACHE: OrderedDict[str, tuple[float,str]] = OrderedDict()


def _parts(url: str):
    try:
        p=urlsplit(url)
        if (p.scheme != 'https' or p.hostname not in _SAFE_HOSTS or
            p.username or p.password or p.port not in (None,443) or
            p.fragment or '\x00' in url or len(url) > 1024):
            return None
        return p
    except (ValueError,TypeError):
        return None


def is_shortlink(raw: str) -> bool:
    p=_parts(raw)
    return bool(p and p.hostname == 'on.soundcloud.com' and
                _SHORT.fullmatch(p.path))


def canonical_target(url: str):
    """Accept only actual tracks and sets, not generic redirects / home / CDN."""
    p=_parts(url)
    if not p or p.hostname not in ('soundcloud.com','www.soundcloud.com','m.soundcloud.com'):
        return None
    items=[x for x in p.path.split('/') if x]
    if not 2 <= len(items) <= 4 or not all(_SLUG.fullmatch(x) for x in items):
        return None
    # SoundCloud tracks /USER/TRACK, optionally with the unlisted s- token.
    # SoundCloud sets /USER/sets/PLAYLIST, optionally with an unlisted s- token.
    is_set=(len(items) in (3,4) and items[1]=='sets')
    is_track=(len(items) in (2,3) and items[1] not in {
        'sets','tracks','likes','reposts','albums','comments','spotlight',
        'recommended','followers','following'})
    if not (is_set or is_track):
        return None
    if (is_track and len(items)==3 and not items[2].startswith('s-')) or (
        is_set and len(items)==4 and not items[3].startswith('s-')):
        return None
    query=parse_qs(p.query)
    # Do not retain marketing tracking parameters; preserve explicit unlisted tokens.
    secret=query.get('secret_token',[''])[0]
    suffix=('?'+urlencode({'secret_token':secret})) if (secret and
        re.fullmatch(r'[A-Za-z0-9_-]{4,120}',secret)) else ''
    return 'https://soundcloud.com/'+'/'.join(items)+suffix


async def resolve_shortlink(raw: str) -> str:
    if not is_shortlink(raw):
        return raw
    now=time.monotonic()
    cached=_CACHE.get(raw)
    if cached and cached[0] > now:
        _CACHE.move_to_end(raw)
        return cached[1]
    # The whole request is bounded, does not follow redirects automatically, and
    # the destination is allowlisted BEFORE every network request.
    import httpx
    current=raw
    try:
        async with asyncio.timeout(30):
            async with httpx.AsyncClient(timeout=httpx.Timeout(15.0,connect=12.0),
                                         follow_redirects=False,trust_env=True) as client:
                for _ in range(5):
                    destination=canonical_target(current)
                    if destination:
                        _CACHE[raw]=(time.monotonic()+600,destination)
                        _CACHE.move_to_end(raw)
                        while len(_CACHE)>96:_CACHE.popitem(last=False)
                        LOG.info('SC98 | shortlink resolved | kind=%s',
                                 'playlist' if '/sets/' in destination else 'track')
                        return destination
                    if not _parts(current):break
                    async with client.stream('GET',current,
                                             headers={'Accept':'text/html'},
                                             follow_redirects=False) as response:
                        if response.status_code not in _REDIRECT:break
                        loc=response.headers.get('location','')
                    if not loc or len(loc)>1024:break
                    candidate=urljoin(current,loc)
                    if not _parts(candidate):break
                    current=candidate
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        LOG.info('SC98 | shortlink resolution unavailable (%s)', type(exc).__name__)
    # Preserve the current player and its exception behavior when inaccessible;
    # never guess a track or replace a failed link with unrelated music.
    LOG.warning('SC98 | could not resolve SoundCloud short link; original preserved')
    return raw
