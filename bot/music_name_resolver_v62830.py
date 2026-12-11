"""BEHANC v6.28.30: scoped /play NAME resolver, independent of lookup monkeypatch order.

Explicit HTTPS URL handling and download_voice are deliberately unchanged.
Only provider-backed search results are turned into canonical public track pages.
No raw CDN, relative, file, localhost or arbitrary external URL is accepted.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import replace
import json
import logging
import os
import re
import time
from types import MethodType
from urllib.parse import parse_qs, urlsplit

LOG = logging.getLogger('media_guard.music.namefix_62830')
_YT = frozenset({'youtube.com','www.youtube.com','m.youtube.com','music.youtube.com','youtu.be'})
_SC = frozenset({'soundcloud.com','www.soundcloud.com','m.soundcloud.com','on.soundcloud.com'})
_ID = re.compile(r'[A-Za-z0-9_-]{11}\Z')


def _setting(name, default, low, high):
    try: return max(low, min(high, int(os.getenv(name, str(default)))))
    except (ValueError, TypeError): return default


def _youtube_id(rec):
    """Flat ytsearch entries may have id only, or `url` as an opaque video ID."""
    if not isinstance(rec, dict): return None
    ie = str(rec.get('ie_key') or rec.get('extractor_key') or rec.get('extractor') or '').lower()
    if ie and 'youtube' not in ie and ie not in ('url','generic'):
        return None
    for key in ('id', 'url'):
        val = rec.get(key)
        if isinstance(val,str) and _ID.fullmatch(val.strip()):
            return val.strip()
    for key in ('webpage_url','original_url','url'):
        val = rec.get(key)
        if not isinstance(val,str) or not val.startswith('https://'): continue
        try:
            p=urlsplit(val)
            host=(p.hostname or '').lower()
            if p.username or p.password or p.port not in (None,443) or host not in _YT: continue
            code=p.path.split('/')[1] if host=='youtu.be' and p.path.strip('/') else parse_qs(p.query).get('v',[''])[0]
            if _ID.fullmatch(code): return code
        except (ValueError,IndexError): continue
    return None


def _candidate(rec, provider):
    from .music_media import safe_meta_url
    if not isinstance(rec,dict): return None
    if provider=='YouTube':
        ident=_youtube_id(rec)
        if ident:
            url=f'https://www.youtube.com/watch?v={ident}'
            try:return safe_meta_url(url)
            except ValueError:return None
    allow = _YT if provider=='YouTube' else _SC
    for key in ('webpage_url','original_url','url'):
        val=rec.get(key)
        if not isinstance(val,str) or not val.startswith('https://'): continue
        try:
            p=urlsplit(val)
            if (p.hostname or '').lower() not in allow or p.username or p.password or p.port not in (None,443):
                continue
            return safe_meta_url(val)
        except (ValueError,TypeError): continue
    return None


def _entries(raw):
    if not isinstance(raw,(bytes,str)) or len(raw)>2_400_000: return []
    try: data=json.loads(raw)
    except (ValueError, TypeError, UnicodeDecodeError): return []
    if not isinstance(data,dict): return []
    entries=data.get('entries')
    return [x for x in (entries if isinstance(entries,list) else [data]) if isinstance(x,dict)][:12]


def _meta_to_track(rec, url, provider, requester, max_duration):
    from .music_media import Track, safe_meta_url
    from .web import public_url
    if not isinstance(rec,dict) or not url:return None
    try:
        safe_meta_url(url)
        seconds=int(float(rec.get('duration') or 0))
    except (ValueError,TypeError,OverflowError): return None
    if not 1 <= seconds <= max_duration: return None
    title=str(rec.get('track') or rec.get('title') or 'Music').strip()[:160]
    artist=str(rec.get('artist') or rec.get('uploader') or rec.get('channel') or rec.get('creator') or 'Unknown artist').strip()[:110]
    thumb=rec.get('thumbnail') or ''
    if not isinstance(thumb,str) or not public_url(thumb): thumb=''
    return Track(title,artist,seconds,url,thumb,provider,requester)


def _ranking(rows, phrase, provider):
    words=set(re.findall(r'\w+',phrase.casefold(),flags=re.UNICODE))
    ranked=[]; seen=set()
    for position,rec in enumerate(rows):
        url=_candidate(rec,provider)
        if not url or url in seen: continue
        seen.add(url)
        title=str(rec.get('title') or '')+' '+str(rec.get('uploader') or rec.get('artist') or '')
        points=len(words & set(re.findall(r'\w+',title.casefold(),flags=re.UNICODE)))
        # Never require exact name matching: provider order breaks ties.
        ranked.append((-points,position,rec,url))
    ranked.sort(key=lambda t:(t[0],t[1]))
    return [(r,u) for _,__,r,u in ranked]


async def _command(args, max_seconds):
    from .music_media import command
    timeout=max(3,int(max_seconds))
    return await asyncio.wait_for(command(args,timeout=timeout),timeout=max_seconds+1)


async def _details(url, provider, requester, max_duration, seconds):
    """One HTTPS webpage lookup. Never accept an extractor's media-CDN URL."""
    from .music_media import safe_meta_url
    safe_meta_url(url)
    raw=await _command(['--ignore-config','--no-playlist','--no-warnings','--dump-single-json',
        '--skip-download','--socket-timeout','6','--retries','0','--',url],seconds)
    for row in _entries(raw):
        canonical=_candidate(row,provider) or url
        track=_meta_to_track(row,canonical,provider,requester,max_duration)
        if track:return track
    return None


async def resolve_name(phrase, requester, max_duration):
    """Discover several candidates. Return only URLs the native downloader approves."""
    from .music_media import MusicError, source_query
    token=source_query(phrase)
    if not token.startswith('ytsearch1:'):
        raise MusicError('O resolvedor de nomes não aceita URLs diretas.')
    name=phrase.strip()
    deadline=time.monotonic()+_setting('MG_PLAY_NAME_BUDGET',30,18,50)
    problems=[]
    for provider,prefix,search_cap in (('YouTube','ytsearch7:',14),('SoundCloud','scsearch5:',11)):
        remaining=deadline-time.monotonic()
        if remaining<4:break
        try:
            raw=await _command(['--ignore-config','--flat-playlist','--no-warnings',
                '--dump-single-json','--skip-download','--socket-timeout','6',
                '--retries','0','--',prefix+name],min(search_cap,remaining-1))
            candidates=_ranking(_entries(raw),name,provider)
            if not candidates:
                problems.append(provider+':empty')
                continue
            # When flat results have duration, no second lookup is necessary.
            for rec,url in candidates:
                track=_meta_to_track(rec,url,provider,requester,max_duration)
                if track:
                    LOG.info('MG30 NAME | provider=%s | flat=1',provider)
                    return track
            for rec,url in candidates[:3]:
                remaining=deadline-time.monotonic()
                if remaining<4:break
                try:
                    track=await _details(url,provider,requester,max_duration,min(10,remaining-1))
                    if track:
                        LOG.info('MG30 NAME | provider=%s | detailed=1',provider)
                        return track
                except asyncio.CancelledError: raise
                except Exception as exc:
                    problems.append(provider+':'+type(exc).__name__)
        except asyncio.CancelledError: raise
        except Exception as exc:
            problems.append(provider+':'+type(exc).__name__)
            LOG.info('MG30 NAME | provider=%s | error=%s',provider,type(exc).__name__)
    LOG.info('MG30 NAME | unavailable | reasons=%s',problems[:6])
    raise MusicError('Não foi possível encontrar uma faixa pública reproduzível por esse nome. Tente outro título ou aguarde a fonte responder.')


def install_for_music(music):
    """Bind to the ACTIVE MusicMedia instance, after all legacy class wrappers.

    Called from /play handler immediately before enqueue. Class reassignment by
    later patches will not replace this per-instance lookup. HTTPS URL requests
    delegate untouched to the previously installed lookup method.
    """
    from .music_media import source_query
    media=music.media
    if getattr(media,'_mg30_name_resolver',False): return False
    original=media.lookup
    cache=OrderedDict()
    pending={}
    guard=asyncio.Lock()
    semaphore=asyncio.Semaphore(_setting('MG_PLAY_NAME_CONCURRENCY',2,1,3))

    async def lookup(self, query, requester=0):
        kind=source_query(query)
        if not kind.startswith('ytsearch1:'):
            return await original(query,requester)  # explicit URL exactly as before
        key=kind.casefold()
        now=time.monotonic()
        saved=cache.get(key)
        if saved and saved[0]>now and 1<=saved[1].duration<=self.max_duration:
            cache.move_to_end(key)
            return replace(saved[1],requester=requester)
        if saved:cache.pop(key,None)
        async with guard:
            job=pending.get(key)
            if job is None or job.done():
                async def work():
                    async with semaphore:
                        result=await resolve_name(query,0,self.max_duration)
                    cache[key]=(time.monotonic()+300,result)
                    cache.move_to_end(key)
                    while len(cache)>48:cache.popitem(last=False)
                    return result
                job=asyncio.create_task(work(),name='mg30_play_name_resolve')
                pending[key]=job
                def clear(task):
                    if pending.get(key) is task:pending.pop(key,None)
                    if not task.cancelled():
                        try:task.exception()
                        except BaseException:pass
                job.add_done_callback(clear)
        return replace(await asyncio.shield(job),requester=requester)

    media.lookup=MethodType(lookup,media)
    media._mg30_name_resolver=True
    LOG.info('MG30 NAME | active instance resolver installed | /play URL unchanged')
    return True
