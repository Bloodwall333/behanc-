"""BEHANC /play NAME => verified public webpage URL => existing URL queue.

The old Media Guard metadata wrappers are never asked to interpret search text.
The already working /play URL path and all /screen handlers remain unchanged.
Uses only the project's guarded yt-dlp command and music source allowlist.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import logging
import re
import time
from urllib.parse import parse_qs, urlsplit

LOG = logging.getLogger('media_guard.music.name_route_v62831')
_YOUTUBE = frozenset(('youtube.com','www.youtube.com','music.youtube.com',
                     'm.youtube.com','youtu.be'))
_SOUNDCLOUD = frozenset(('soundcloud.com','www.soundcloud.com',
                        'm.soundcloud.com','on.soundcloud.com'))
_VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}\Z')
_LOOKUP_LOCK = asyncio.Lock()
_LOOKUP_CACHE = OrderedDict()
_LOOKUP_TASKS = {}
_MAX_JSON = 2_500_000


def _name_or_url(value):
    """Names (including 'Artist: Track') remain searches; URLs use existing guard."""
    from .music_media import MusicError, source_query
    if not isinstance(value, str):
        raise MusicError('Informe o nome da música ou uma URL pública HTTPS.')
    text = value.strip()
    if not text or len(text) > 240 or any(x in text for x in ('\x00','\r','\n')):
        raise MusicError('Informe o nome da música com até 240 caracteres.')
    # Preserve the native source validation for all explicit URL-like forms.
    if (re.match(r'^[A-Za-z][\w+.-]*://', text) or
        text.startswith(('//','www.','youtube.','soundcloud.')) or
        text.lower().startswith(('http:','https:','file:','ftp:','javascript:','data:'))):
        return False, source_query(text)
    # Plain-language search can contain a colon, e.g. "Artist: Track".
    return True, text


def _safe_page(value, provider):
    from .music_media import safe_meta_url
    if not isinstance(value,str) or not value.startswith('https://'):
        return None
    try:
        parsed=urlsplit(value)
        host=(parsed.hostname or '').lower()
        allow=_YOUTUBE if provider=='YouTube' else _SOUNDCLOUD
        if (host not in allow or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None,443)):
            return None
        safe_meta_url(value)
        if host in _YOUTUBE:
            ident = (parsed.path.strip('/').split('/')[0] if host=='youtu.be'
                     else parse_qs(parsed.query).get('v',[''])[0])
            if not _VIDEO_ID.fullmatch(ident):
                if parsed.path.startswith(('/shorts/','/live/')):
                    ident=parsed.path.strip('/').split('/')[1]
                else:
                    return None
            if _VIDEO_ID.fullmatch(ident):
                canonical='https://www.youtube.com/watch?v='+ident
                safe_meta_url(canonical)
                return canonical
            return None
        # SoundCloud short links redirect to its public track pages, retained
        # only if explicitly returned by the SoundCloud provider.
        return value
    except (ValueError,TypeError):
        return None


def canonical_page(entry, provider):
    """Do not use CDN/raw audio, opaque relative paths, or arbitrary hosts."""
    if not isinstance(entry,dict):
        return None
    ie=str(entry.get('ie_key') or entry.get('extractor_key') or
           entry.get('extractor') or '').lower()
    if provider=='YouTube' and ie and ('youtube' not in ie and ie not in ('generic','url')):
        return None
    if provider=='SoundCloud' and ie and ('soundcloud' not in ie and ie not in ('generic','url')):
        return None
    if provider=='YouTube':
        # Flat search results can provide ONLY the eleven-character video ID.
        for prop in ('id','url'):
            ident=entry.get(prop)
            if isinstance(ident,str) and _VIDEO_ID.fullmatch(ident.strip()):
                candidate='https://www.youtube.com/watch?v='+ident.strip()
                return _safe_page(candidate,provider)
    for prop in ('webpage_url','original_url','url'):
        found=_safe_page(entry.get(prop),provider)
        if found:
            return found
    return None


def _extract(raw, provider, query, duration_limit):
    if not isinstance(raw,(bytes,str)) or len(raw)>_MAX_JSON:
        return []
    try:
        info=json.loads(raw)
    except (UnicodeDecodeError,TypeError,ValueError):
        return []
    if not isinstance(info,dict):
        return []
    rows=info.get('entries')
    if not isinstance(rows,list):
        rows=[info]
    terms=set(re.findall(r'\w+',query.casefold(),flags=re.UNICODE))
    found=[]; seen=set()
    for i,row in enumerate(rows[:15]):
        uri=canonical_page(row,provider)
        if not uri or uri in seen:
            continue
        seen.add(uri)
        duration=row.get('duration')
        if duration not in (None,''):
            try:
                length=float(duration)
                if length <= 0 or length > duration_limit:
                    continue
            except (ValueError,TypeError,OverflowError):
                pass  # Unknown duration validated by existing URL lookup.
        if row.get('is_live') is True or row.get('live_status') in ('is_live','is_upcoming'):
            continue
        headline=(str(row.get('title') or '')+' '+str(row.get('uploader') or '')+' '+
                  str(row.get('artist') or '')).casefold()
        score=len(terms & set(re.findall(r'\w+',headline,flags=re.UNICODE)))
        found.append((-score,i,uri))
    return [url for _,__,url in sorted(found)]


async def _search(source_query, *, seconds):
    """The existing guarded worker owns DNS/network/yt-dlp safety controls."""
    from .music_media import command
    return await asyncio.wait_for(command([
        '--ignore-config','--no-warnings','--flat-playlist','--dump-single-json',
        '--skip-download','--socket-timeout','7','--retries','0','--',source_query],
        timeout=int(seconds)),timeout=seconds+1)


async def _discover(name, duration_limit):
    from .music_media import MusicError
    candidates=[]; errors=[]
    deadline=time.monotonic()+28.0
    for provider,prefix,budget in (('YouTube','ytsearch6:',14),
                                   ('SoundCloud','scsearch5:',10)):
        remaining=deadline-time.monotonic()
        if remaining<3:
            break
        try:
            result=await _search(prefix+name,seconds=min(remaining-1,budget))
            candidates+=_extract(result,provider,name,duration_limit)
            if candidates:
                LOG.info('MG31 NAME_DISCOVER | provider=%s | valid_pages=%s', provider,len(candidates))
                return candidates[:6]
            errors.append(provider+':no_public_page')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code=getattr(exc,'code',type(exc).__name__)
            LOG.warning('MG31 NAME_DISCOVER | provider=%s | error_code=%s',provider,code)
            errors.append(provider+':'+str(code)[:25])
            if code in ('RATE_LIMIT','BOT_CHALLENGE','HTTP_403','JS_RUNTIME'):
                # Do not hammer this source again; another provider can still work.
                continue
    LOG.warning('MG31 NAME_DISCOVER | no_valid_pages | causes=%s',','.join(errors)[:135])
    raise MusicError('A pesquisa não encontrou uma página pública reproduzível. Consulte /musicdiag e o log MG31.')


async def discover(name, duration_limit):
    """Coalesced search. Failed results are never cached as successes."""
    key=(name.casefold().strip(),int(duration_limit))
    now=time.monotonic()
    cached=_LOOKUP_CACHE.get(key)
    if cached and cached[0]>now:
        _LOOKUP_CACHE.move_to_end(key)
        return list(cached[1])
    async with _LOOKUP_LOCK:
        pending=_LOOKUP_TASKS.get(key)
        if pending is None or pending.done():
            async def job():
                result=await _discover(name,duration_limit)
                _LOOKUP_CACHE[key]=(time.monotonic()+420,tuple(result))
                _LOOKUP_CACHE.move_to_end(key)
                while len(_LOOKUP_CACHE)>64:
                    _LOOKUP_CACHE.popitem(last=False)
                return result
            pending=asyncio.create_task(job(),name='mg31_music_name_discovery')
            _LOOKUP_TASKS[key]=pending
            def cleanup(task):
                if _LOOKUP_TASKS.get(key) is task:
                    _LOOKUP_TASKS.pop(key,None)
                if not task.cancelled():
                    try:task.exception()
                    except BaseException:pass
            pending.add_done_callback(cleanup)
    return list(await asyncio.shield(pending))


async def enqueue_approved(music, text, requester, chat_id, enqueue_original):
    """Names NEVER reach old lookup: convert to HTTPS pages *before* enqueue."""
    from .music_media import MusicError, safe_meta_url
    from .music_reliability_v577 import MusicProviderError
    named, source=_name_or_url(text)
    if not named:
        LOG.info('MG31 PLAY_ROUTE | mode=direct_url | unchanged=1')
        return await enqueue_original(music, source, requester, chat_id)
    candidates=await discover(source,music.media.max_duration)
    last_error=None
    for attempt,url in enumerate(candidates[:4],1):
        safe_meta_url(url)
        LOG.info('MG31 PLAY_ROUTE | mode=name | attempt=%d | url_host=%s | canonical=1',
                 attempt,(urlsplit(url).hostname or '').lower())
        try:
            # Call THE SAME queue used by /play URL. No name or ytsearch token
            # ever reaches any legacy MusicMedia.lookup wrapper.
            result=await enqueue_original(music,url,requester,chat_id)
            LOG.info('MG31 PLAY_ROUTE | mode=name | result=queued | candidate=%d',attempt)
            return result
        except asyncio.CancelledError:
            raise
        except (MusicError,MusicProviderError) as exc:
            last_error=exc
            code=getattr(exc,'code','')
            LOG.warning('MG31 PLAY_ROUTE | mode=name | candidate=%d | url_lookup_error=%s',
                        attempt,code or type(exc).__name__)
            if code in ('RATE_LIMIT','BOT_CHALLENGE','HTTP_403','DEPENDENCY','JS_RUNTIME'):
                break
    if last_error:
        LOG.warning('MG31 PLAY_ROUTE | name candidates exhausted | last_error=%s',type(last_error).__name__)
    raise MusicError('A busca encontrou vídeos, mas o provedor não conseguiu abrir uma faixa pública. Consulte o log MG31.')
