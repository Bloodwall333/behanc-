"""BEHANC /play fast path: bounded discovery + verified per-track local audio cache.

Music-only extension installed after the existing latency/playlist wrappers.
Does not patch /screen, FFmpeg, PyTgCalls, NTgCalls or MTProto.
"""
from __future__ import annotations
import asyncio
from collections import OrderedDict
from dataclasses import replace
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
from urllib.parse import urlsplit, urlunsplit, parse_qs

LOG = logging.getLogger('media_guard.music.fastpath_62828')
_INSTALLED = False


def _number(name, default, low, high):
    try:
        return max(low, min(high, int(os.getenv(name, str(default)))))
    except (ValueError, TypeError):
        return default


def _named(text):
    return not text.lower().startswith(('https://', 'http://'))


def _canonical(value):
    from .music_media import safe_meta_url
    url = safe_meta_url(value)
    p = urlsplit(url)
    host = (p.hostname or '').lower()
    if host in ('www.youtube.com', 'youtube.com', 'music.youtube.com', 'm.youtube.com'):
        ident = parse_qs(p.query).get('v', [''])[0]
        if re.fullmatch(r'[A-Za-z0-9_-]{11}', ident):
            return 'https://www.youtube.com/watch?v=' + ident
    if host == 'youtu.be':
        ident = p.path.strip('/').split('/')[0]
        if re.fullmatch(r'[A-Za-z0-9_-]{11}', ident):
            return 'https://www.youtube.com/watch?v=' + ident
    # Drop fragment only. Don't modify SoundCloud/redirect tokens.
    return urlunsplit((p.scheme, p.netloc, p.path, p.query, ''))


def _url_from_entry(rec, provider='YouTube'):
    """Turn yt-dlp flat-search results into a *webpage* URL, not CDN URLs.

    ytsearch often returns an 11-character ID and an intermediate ``url``
    which is not a navigable HTTPS page. Reconstruct the canonical page only
    for entries identified as YouTube. Keep the downloader HTTPS allowlist.
    """
    if not isinstance(rec, dict):
        return None
    from .music_media import safe_meta_url
    for prop in ('webpage_url', 'original_url', 'url'):
        value=rec.get(prop)
        if not isinstance(value,str):
            continue
        if value.startswith('https://'):
            try:
                candidate=_canonical(value)
                safe_meta_url(candidate)
                return candidate
            except (ValueError,TypeError):
                pass
    provider=(provider or '').casefold()
    ie=str(rec.get('ie_key') or rec.get('extractor_key') or rec.get('extractor') or '').casefold()
    source_is_youtube=('youtube' in provider or 'youtube' in ie)
    for raw in (rec.get('id'),rec.get('url'),rec.get('webpage_url_basename')):
        if not isinstance(raw,str):
            continue
        candidate=raw.strip()
        if candidate.startswith('youtube:'):
            candidate=candidate.split(':',1)[1]
        if source_is_youtube and re.fullmatch(r'[A-Za-z0-9_-]{11}',candidate):
            return 'https://www.youtube.com/watch?v='+candidate
    return None


def _flat_list(raw):
    if len(raw) > 1_900_000:
        return []
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(obj, dict):
        return []
    entries = obj.get('entries')
    return [x for x in (entries if isinstance(entries, list) else [obj]) if isinstance(x, dict)][:8]


def _rank(items, query, provider='YouTube'):
    """Prefer relevant titles, but never treat no word overlap as an invalid search.

    Artist transliterations, aliases and remixes often have different tokens.
    The provider's own ranking remains the tie-breaker.
    """
    words=set(re.findall(r'[\w\u00c0-\u024f]+',query.casefold()))
    scored=[]
    for idx,item in enumerate(items):
        url=_url_from_entry(item,provider)
        if not url:
            continue
        title=str(item.get('track') or item.get('title') or '')[:160]
        artist=str(item.get('artist') or item.get('channel') or item.get('uploader') or '')[:110]
        tokens=set(re.findall(r'[\w\u00c0-\u024f]+',(title+' '+artist).casefold()))
        score=len(words & tokens)
        scored.append((score,-idx,item,url))
    scored.sort(reverse=True,key=lambda a:(a[0],a[1]))
    return [(item,url) for _,__,item,url in scored]


def _track(item, url, requester, max_duration, allow_unknown=False):
    from .music_media import Track
    from .web import public_url
    try:
        seconds = int(float(item.get('duration') or 0))
    except (ValueError, TypeError, OverflowError):
        seconds = 0
    # A link the member pasted is trusted even when the extractor omits the
    # duration (common on SoundCloud/YouTube without the JS player); only
    # search results need a duration to rank them.
    if seconds > max_duration or (seconds < 1 and not allow_unknown):
        return None
    title = str(item.get('track') or item.get('title') or 'Music')[:160]
    artist = str(item.get('artist') or item.get('channel') or item.get('uploader')
                 or item.get('creator') or 'Unknown artist')[:110]
    thumb = item.get('thumbnail') or ''
    if not isinstance(thumb, str) or not public_url(thumb):
        thumb = ''
    source='SoundCloud' if 'soundcloud.com' in (urlsplit(url).hostname or '').lower() else 'YouTube'
    return Track(title,artist,seconds,url,thumb,source,requester)


def _hard_error(exc):
    code = getattr(exc, 'code', '')
    return code in {'RATE_LIMIT', 'BOT_CHALLENGE', 'HTTP_403', 'AGE_RESTRICTED',
                    'PRIVATE', 'RIGHTS', 'REGION', 'JS_RUNTIME', 'DEPENDENCY'}


async def _call(args, seconds):
    # Uses the existing guarded music downloader and its provider classification.
    from . import music_media
    try:
        return await asyncio.wait_for(music_media.command(args,timeout=int(seconds)), timeout=seconds + 1.0)
    except asyncio.TimeoutError:
        from .music_media import MusicError
        raise MusicError('the music source took too long to answer\n\ntry again') from None


async def _detailed(url, requester, max_duration, seconds):
    from .music_media import MusicError
    safe=_canonical(url)
    data=await _call([
        '--ignore-config','--no-playlist','--no-warnings','--dump-single-json',
        '--skip-download','--socket-timeout','20','--retries','1','--',safe],seconds)
    rows=_flat_list(data)
    if not rows:
        raise MusicError("the source didn't return the track details\n\ntry another link")
    for row in rows:
        final=_url_from_entry(row,'YouTube' if 'youtu' in safe else 'SoundCloud') or safe
        track=_track(row,final,requester,max_duration,allow_unknown=True)
        if track:
            return track
    raise MusicError(f'that one is too long\n\nmax is {max_duration//60}m per track')


async def _fast_lookup(query, requester, max_duration, web=None):
    from .music_media import MusicError,source_query
    source=source_query(query)
    if not source.startswith('ytsearch'):
        from .music_links import describe
        track=await describe(web,source,requester)
        if track is not None:
            return track
        return await _detailed(source,requester,max_duration,
                               _number('MG_PLAY_URL_TIMEOUT',75,10,90))

    name=query.strip()
    deadline=time.monotonic()+_number('MG_PLAY_NAME_BUDGET',75,14,90)
    reasons=[]
    for provider,search_str,cap in (
        ('YouTube','ytsearch5:'+name,40),
        ('SoundCloud','scsearch5:'+name,40),
    ):
        remaining=deadline-time.monotonic()
        if remaining<2.0:
            break
        try:
            raw=await _call([
                '--ignore-config','--flat-playlist','--no-warnings',
                '--dump-single-json','--skip-download','--socket-timeout','15',
                '--retries','0','--',search_str],min(cap,remaining-0.5))
            candidates=_rank(_flat_list(raw),name,provider)
            # Accept known-duration flat results without any second request.
            for item,url in candidates:
                track=_track(item,url,requester,max_duration)
                if track:
                    LOG.info('MG29 SEARCH | provider=%s | flat=1 | title=%s',provider,track.title[:55])
                    return track
            # Resolve several *different* candidates if flat JSON lacks duration.
            for item,url in candidates[:3]:
                remaining=deadline-time.monotonic()
                if remaining < 4.0:
                    break
                try:
                    track=await _detailed(url,requester,max_duration,min(40,remaining-0.5))
                    LOG.info('MG29 SEARCH | provider=%s | detailed=1',provider)
                    return track
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    reasons.append((provider,type(exc).__name__))
                    continue
            if not candidates:
                reasons.append((provider,'no_valid_page_candidates'))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reasons.append((provider,getattr(exc,'code',type(exc).__name__)))
            LOG.info('MG29 SEARCH | provider=%s | failed=%s',provider,reasons[-1][1])
    LOG.info('MG29 SEARCH | no_track | reasons=%s',reasons[:5])
    raise MusicError("couldn't find that track\n\ntry artist + title, or drop a yt / soundcloud link")


def _cache_root(folder):
    root=folder.parent/'.mg_music_audio_cache_62828'
    if root.is_symlink():
        raise OSError('Music cache cannot be a symlink')
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    return root


def _cache_key(track):
    return hashlib.sha256(_canonical(track.url).encode('utf-8')).hexdigest()


def _cache_items(root,limit=96*1024*1024,max_age=12*3600):
    """Evict only files created by this cache: 12h age, 24 entries, 96MiB."""
    now=time.time(); files=[]
    for item in root.iterdir():
        if not item.is_file() or item.is_symlink() or not re.fullmatch(
                r'[0-9a-f]{64}\.(m4a|mp4|webm|opus|ogg|mp3|aac|flac|wav)',item.name):
            continue
        try:
            st=item.stat()
            if now-st.st_mtime>max_age or st.st_size<=0:
                item.unlink(missing_ok=True)
            else:
                files.append((st.st_mtime,item,st.st_size))
        except OSError:
            continue
    files.sort() # oldest first
    total=sum(size for _,_,size in files)
    while files and (len(files)>24 or total>limit):
        _,item,size=files.pop(0)
        try:
            item.unlink(missing_ok=True)
            total-=size
        except OSError:
            pass


def _find_cache(root,key,max_bytes):
    for suffix in ('m4a','mp4','webm','opus','ogg','mp3','aac','flac','wav'):
        path=root/(key+'.'+suffix)
        if path.is_file() and not path.is_symlink():
            try:
                if 0<path.stat().st_size<=max_bytes and time.time()-path.stat().st_mtime<=12*3600:
                    return path
            except OSError:
                pass
    return None


async def _verify(path,track):
    from .call_media import probe_media
    from .music_media import learn_duration
    data=await probe_media(path)
    learn_duration(track,data)
    return any(x.get('codec_type')=='audio' for x in data.get('streams',[]))


def install():
    """Install after MG29, leaving collection queue & /screen code untouched."""
    from .music_media import MusicMedia, MusicError, source_query
    global _INSTALLED
    if _INSTALLED or getattr(MusicMedia.lookup,'_mg62828',False):
        return False
    previous_download=MusicMedia.download_voice
    sem=asyncio.Semaphore(_number('MG_PLAY_LOOKUP_CONCURRENCY',2,1,4))
    jobs={}
    cache=OrderedDict()
    lock=asyncio.Lock()
    voice_locks={}

    async def lookup(self,query,requester=0):
        key=source_query(query)
        cache_key=key.casefold() if key.startswith('ytsearch') else key
        now=time.monotonic()
        value=cache.get(cache_key)
        if value and value[0]>now:
            cache.move_to_end(cache_key)
            if 0<=value[1].duration<=self.max_duration:
                return replace(value[1],requester=requester)
        if value:
            cache.pop(cache_key,None)
        async with lock:
            job=jobs.get(cache_key)
            if job is None:
                async def resolve():
                    async with sem:
                        item=await _fast_lookup(query,0,self.max_duration,getattr(self,'web',None))
                    if not 0<=item.duration<=self.max_duration:  # 0: learned from the file
                        raise MusicError('track outside configured duration limit')
                    cache[cache_key]=(time.monotonic()+300,item)
                    cache.move_to_end(cache_key)
                    while len(cache)>64:cache.popitem(last=False)
                    return item
                job=asyncio.create_task(resolve(),name='mg28_music_fast_lookup')
                jobs[cache_key]=job
                def clean(task):
                    if jobs.get(cache_key) is task:jobs.pop(cache_key,None)
                    if not task.cancelled():
                        try:task.exception()
                        except BaseException:pass
                job.add_done_callback(clean)
        return replace(await asyncio.shield(job),requester=requester)

    async def download_voice(self,track,folder):
        # Same native source format and FFmpeg/NTgCalls path as before.
        folder=Path(folder)
        try:
            root=_cache_root(folder)
            key=_cache_key(track)
        except (OSError,ValueError):
            return await previous_download(self,track,folder)
        if len(voice_locks)>128:
            for old_key,old_lock in list(voice_locks.items()):
                if old_key!=key and not old_lock.locked():
                    voice_locks.pop(old_key,None)
                if len(voice_locks)<=96:
                    break
        guard=voice_locks.setdefault(key,asyncio.Lock())
        async with guard:
            saved=await asyncio.to_thread(_find_cache,root,key,self.max_bytes)
            if saved:
                target=folder/('voice'+saved.suffix)
                folder.mkdir(parents=True,exist_ok=True)
                try:
                    await asyncio.to_thread(shutil.copyfile,saved,target)
                    if await _verify(target,track):
                        LOG.info('MG28 AUDIO CACHE | hit | extension=%s',saved.suffix)
                        return target
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                target.unlink(missing_ok=True)
                saved.unlink(missing_ok=True)
            result=await previous_download(self,track,folder)
            # Previous native downloader has already verified an audio stream.
            if Path(result).is_file():
                cached=root/(key+result.suffix.lower())
                try:
                    await asyncio.to_thread(shutil.copyfile,result,cached)
                    await asyncio.to_thread(_cache_items,root)
                except (OSError,ValueError):
                    LOG.debug('MG28 AUDIO CACHE | not persisted')
            return result

    lookup._mg62828=True
    lookup._mg62829=True
    download_voice._mg62828=True
    MusicMedia.lookup=lookup
    MusicMedia.download_voice=download_voice
    _INSTALLED=True
    LOG.info('MG29 MUSIC | installed | bounded flat search | native audio cache | screen untouched')
    return True
