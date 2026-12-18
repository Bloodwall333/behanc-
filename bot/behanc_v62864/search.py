"""Fast search inventories. Resolve precisely the chosen source before enqueue."""
from __future__ import annotations
import asyncio
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, replace
import json
import math
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit

SELECTED = ContextVar('behanc64_selected_track', default=None)
YT_ID = re.compile(r'[A-Za-z0-9_-]{11}')
SLUG = re.compile(r'/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/?')


def canonical(value):
    if not isinstance(value, str) or len(value) > 2000:
        return None
    try:
        p = urlsplit(value)
        if p.scheme != 'https' or p.username or p.password or p.port not in (None, 443):
            return None
        host = (p.hostname or '').lower()
        if host in ('youtube.com', 'www.youtube.com', 'music.youtube.com', 'm.youtube.com'):
            vid = (parse_qs(p.query).get('v') or [''])[0] if p.path == '/watch' else (
                p.path.strip('/').split('/')[-1] if p.path.startswith(('/shorts/', '/live/')) else '')
            return 'https://www.youtube.com/watch?v=' + vid if YT_ID.fullmatch(vid) else None
        if host == 'youtu.be':
            vid = p.path.strip('/')
            return 'https://www.youtube.com/watch?v=' + vid if YT_ID.fullmatch(vid) else None
        if host in ('soundcloud.com', 'www.soundcloud.com', 'm.soundcloud.com') and SLUG.fullmatch(p.path):
            if p.path.strip('/').split('/')[1] not in ('sets','likes','tracks','reposts','albums'):
                return 'https://soundcloud.com' + p.path.rstrip('/')
    except ValueError:
        return None
    return None


def candidates(raw, source, maximum):
    data = json.loads(raw)
    if not isinstance(data, dict):
        return []
    values = data.get('entries') if isinstance(data.get('entries'), list) else [data]
    result, seen = [], set()
    for rec in values[:12]:
        if not isinstance(rec, dict) or rec.get('is_live') or rec.get('live_status') in ('is_live','is_upcoming'):
            continue
        page = next((url for key in ('webpage_url','original_url','url')
                     if (url := canonical(rec.get(key)))), None)
        if not page and source == 'YouTube' and YT_ID.fullmatch(str(rec.get('id') or '')):
            page = 'https://www.youtube.com/watch?v=' + rec['id']
        title = str(rec.get('track') or rec.get('title') or '').strip()[:160]
        try:
            duration = float(rec.get('duration') or 0)
            if not math.isfinite(duration) or duration < 0 or duration > maximum:
                continue
        except (ValueError, TypeError):
            duration = 0
        if not page or not title or page in seen:
            continue
        if source == 'YouTube' and 'youtube.com/' not in page:
            continue
        if source == 'SoundCloud' and 'soundcloud.com/' not in page:
            continue
        seen.add(page)
        # Public artwork only; the existing media renderer validates the host.
        artwork=str(rec.get('thumbnail') or '')
        if source=='YouTube' and not artwork and 'youtube.com/watch' in page:
            video_id=(parse_qs(urlsplit(page).query).get('v') or [''])[0]
            if YT_ID.fullmatch(video_id):
                artwork='https://i.ytimg.com/vi/'+video_id+'/hqdefault.jpg'
        if not artwork.startswith('https://') or len(artwork)>900:artwork=''
        result.append({'url':page, 'title':title, 'artist':str(rec.get('artist') or
            rec.get('uploader') or rec.get('channel') or 'Unknown artist')[:110],
            'duration':int(duration), 'source':source, 'thumbnail':artwork})
    return result[:6]


@dataclass
class Session:
    token: str
    chat: int
    user: int
    tracks: list
    expires: float
    message: object = None
    state: str = 'pending'
    lock: object = None

    def __post_init__(self):
        self.lock = asyncio.Lock()

    def permitted(self, chat, user, now=None):
        return self.chat == chat and self.user == user and (
            time.monotonic() if now is None else now) < self.expires


class Search:
    def __init__(self, service):
        self.s = service
        self.cache = OrderedDict()
        self.jobs = {}
        self.sessions = OrderedDict()
        self.limit = asyncio.Semaphore(2)
        self.art = OrderedDict()
        self.details = OrderedDict()
        self.detail_limit = asyncio.Semaphore(2)
        # Trusted flat-extractor hits already validated by candidates(); the
        # picker can enqueue them without a redundant full metadata subprocess.
        self.quick = OrderedDict()

    async def command(self, args, timeout):
        from ..music_media import command
        return await command(['--ignore-config','--no-playlist','--no-warnings',
            '--skip-download','--socket-timeout','5','--retries','0',*args], timeout=timeout)

    @staticmethod
    def _fingerprint(row):
        return (row.get('url'),row.get('title'),row.get('artist'),
                row.get('duration'),row.get('source'),row.get('thumbnail',''))

    def _remember(self, rows):
        now=time.monotonic()
        for row in rows:
            if not isinstance(row,dict):continue
            key=self._fingerprint(row)
            if not isinstance(row.get('duration'),int) or row['duration']<=0:continue
            if not canonical(row.get('url')) or row.get('source') not in ('YouTube','SoundCloud'):continue
            self.quick[key]=(now+110,dict(row))
            self.quick.move_to_end(key)
        while len(self.quick)>96:
            self.quick.popitem(last=False)

    async def find(self, query, maximum):
        key = (query.casefold().strip(), maximum)
        cached = self.cache.get(key)
        if cached and cached[0] > time.monotonic():
            rows=list(cached[1]);self._remember(rows)
            return rows
        task = self.jobs.get(key)
        if not task:
            if len(self.jobs) >= 8:
                raise ValueError('Music search is busy. Please try again shortly.')
            async def lookup():
                async with self.limit:
                    stop = time.monotonic() + 24
                    for source, prefix in (('YouTube','ytsearch6:'), ('SoundCloud','scsearch6:')):
                        remaining = int(stop-time.monotonic())
                        if remaining < 3:
                            break
                        try:
                            raw = await self.command(['--flat-playlist','--dump-single-json',
                                '--',prefix+query], min(12, remaining))
                            results = candidates(raw, source, maximum)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            continue
                        if results:
                            self._remember(results)
                            self.cache[key] = (time.monotonic()+90, tuple(results))
                            while len(self.cache) > 48:
                                self.cache.popitem(last=False)
                            return results
                    raise ValueError('No matching public track was found. Try the artist and song title.')
            task = asyncio.create_task(lookup(), name='behanc64_search')
            self.jobs[key] = task
            def done(job):
                self.jobs.pop(key, None)
                if not job.cancelled():
                    job.exception()
            task.add_done_callback(done)
        return list(await asyncio.shield(task))

    async def resolve(self, candidate, requester, maximum):
        from ..music_media import Track
        page=canonical(candidate.get('url'))
        if not page:
            raise ValueError('The selected track does not have a supported source.')
        fingerprint=self._fingerprint(candidate)
        quick=self.quick.get(fingerprint)
        if (quick and quick[0]>time.monotonic() and quick[1]==candidate and
            isinstance(candidate.get('duration'),int) and
            1<=candidate['duration']<=int(maximum) and
            candidate.get('source') in ('YouTube','SoundCloud') and
            # Unknown artwork still uses full metadata to protect Telegraph.
            isinstance(candidate.get('thumbnail'),str) and
            candidate['thumbnail'].startswith('https://')):
            self.quick.move_to_end(fingerprint)
            from ..music_media import Track
            return Track(candidate['title'],candidate['artist'],candidate['duration'],
                         page,candidate['thumbnail'],candidate['source'],requester)
        key=(page,candidate['source'],int(maximum))
        cached=self.details.get(key)
        if cached and cached[0]>time.monotonic():
            self.details.move_to_end(key)
            return replace(cached[1],requester=requester)
        async with asyncio.timeout(20):
            async with self.detail_limit:
                # Recheck after waiting for the shared metadata budget.
                cached=self.details.get(key)
                if cached and cached[0]>time.monotonic():
                    return replace(cached[1],requester=requester)
                raw = await self.command(['--dump-single-json','--',page], 15)
        info = json.loads(raw)
        found = candidates(raw, candidate['source'], maximum)
        if not found or canonical(found[0]['url']) != canonical(candidate['url']):
            raise ValueError('The selected track is unavailable. Choose another result.')
        if candidate['source']=='YouTube' and info.get('id') and (
                parse_qs(urlsplit(candidate['url']).query).get('v',[''])[0] != info['id']):
            raise ValueError('The provider returned a different video. Choose another result.')
        item = found[0]
        if not 1 <= item['duration'] <= maximum:
            raise ValueError('The selected track has no supported duration.')
        thumbs = []
        if isinstance(info.get('thumbnail'), str):
            thumbs.append(info['thumbnail'])
        def area(x):
            try:
                return min(16_000_000,max(0,int(x.get('width') or 0)*int(x.get('height') or 0)))
            except (ValueError,TypeError):
                return 0
        for row in sorted((x for x in (info.get('thumbnails') or []) if isinstance(x, dict)),
                          key=area,reverse=True):
            if isinstance(row.get('url'), str):
                thumbs.append(row['url'])
        self.art[item['url']] = tuple(dict.fromkeys(thumbs))[:8]
        self.art.move_to_end(item['url'])
        while len(self.art) > 64:
            self.art.popitem(last=False)
        thumb = next((x for x in thumbs if x.startswith('https://')), '')
        result=Track(item['title'],item['artist'],item['duration'],item['url'],
                     thumb,item['source'],requester)
        self.details[key]=(time.monotonic()+120,replace(result,requester=0))
        while len(self.details)>64:
            self.details.popitem(last=False)
        return result

    def session(self, chat, user, tracks):
        # Distinct searches have distinct tokens. Never invalidate another
        # pending search when several users (or one user) search in parallel.
        active=sum(1 for old in self.sessions.values() if
                   old.chat==chat and old.user==user and
                   old.state in ('pending','validating') and old.expires>time.monotonic())
        if active>=4:
            raise ValueError('Maximum four open music selections per user. Finish one first.')
        session = Session(secrets.token_hex(8), chat, user, tracks, time.monotonic()+90)
        self.sessions[session.token] = session
        while len(self.sessions) > 128:
            self.sessions.popitem(last=False)
        return session

    def prune(self):
        now = time.monotonic()
        expired = []
        for key, item in list(self.sessions.items()):
            if item.expires <= now:
                if item.state in ('pending','validating'):
                    item.state = 'expired'
                    expired.append(item)
                self.sessions.pop(key, None)
        return expired

    async def close(self):
        for task in list(self.jobs.values()):
            task.cancel()
        await asyncio.gather(*list(self.jobs.values()), return_exceptions=True)
