"""BEHANC 6.28.97 | bounded multi-source music-lyrics resolver.

Only lyrics metadata and lyrics of requested tracks are handled here.
Sources are public documented APIs: LiriQo (multi-provider), LRCLIB and lyrics.ovh.
No Telegram credentials, payment, custom audio processing or scraping.

The caller handles Telegram messages, single-consumption callbacks and their
lifetimes. The returned tuple is compatible with play95._lyric_body:
    ((timestamp_seconds, line), ...), plain_text
"""
from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import logging
import os
import re
import time
import unicodedata
from urllib.parse import parse_qs, quote, urlsplit

LOG = logging.getLogger('behanc.lyrics97')
LRC = re.compile(r'^\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\]\s*(.*?)\s*$')
DECOR = re.compile(
    r'\s*[\[(](?:official|lyric|lyrics|audio|video|music video|clipe|visualizer|'
    r'visualizador|remaster(?:ed)?|HD|4K|8K|prod\.?|produced by|ao vivo|'
    r'live version|album version|legendado|tradu[cç][aã]o|full album|topic)'
    r'[^\])]*[\])]', re.I)
CHANNEL = re.compile(r'\s*(?:-\s*topic|vevo|official|records|music|tudubom records)\s*$', re.I)
FEATURE = re.compile(r'\s+(?:ft\.?|feat\.?|featuring|part\.?|partic ipa[cç][aã]o)\s+.+$', re.I)
USER_AGENT = 'BEHANC-MediaGuard/6.28.97 (https://t.me/NewBehancBot)'
MAX_JSON = 400_000


def norm(v):
    v = unicodedata.normalize('NFKD', str(v or '')).casefold()
    v = unicodedata.normalize('NFKC', ''.join(c for c in v if not unicodedata.combining(c)))
    # Matching is Unicode-aware (CJK, Cyrillic, Arabic, Devanagari, Latin).
    # Only lookup keys are normalized; displayed lyrics stay byte-for-byte.
    return ' '.join(''.join(c if c.isalnum() else ' ' for c in v).split())


def clean(raw):
    raw = str(raw or '').strip()[:170]
    raw = DECOR.sub(' ', raw)
    raw = re.sub(r'\s+', ' ', raw).strip(' -|[]()')
    return raw


def no_feature(value):
    return FEATURE.sub('', clean(value)).strip(' -|')


def seconds(value):
    try: return int(float(value))
    except (TypeError, ValueError, OverflowError): return 0


def variants(track):
    """Use only recording metadata; uploader can be a label, not an artist."""
    title = clean(getattr(track, 'title', ''))
    artist = clean(getattr(track, 'artist', ''))
    artist = CHANNEL.sub('', artist).strip() or artist
    if norm(artist) in ('unknown', 'unknown artist', 'music', 'youtube', 'various artists'):
        artist = ''
    out, seen = [], set()
    def add(t, a):
        t, a = clean(t), clean(a)
        if not t or not a: return
        k = (norm(t), norm(a))
        if k[0] and k[1] and k not in seen:
            out.append((t, a)); seen.add(k)
    splits = re.split(r'\s+[-–—]\s+', title, maxsplit=1)
    song_titles = []
    if len(splits) == 2 and len(splits[0]) < 95 and len(splits[1]) > 1:
        add(splits[1], splits[0])
        song_titles.append(splits[1])
    if artist:
        add(title, artist)
        if len(splits) == 2:
            add(splits[1], artist)
    for t, a in list(out):
        if no_feature(t) != t: add(no_feature(t), a)
    song_titles += [no_feature(title), title]
    song_titles = list(dict.fromkeys(x for x in map(clean,song_titles) if x))
    return out[:5], song_titles[:3]


def youtube_id(track):
    url = str(getattr(track, 'url', '') or '')
    try:
        p = urlsplit(url)
        if p.scheme != 'https' or p.username or p.password: return ''
        host = (p.hostname or '').lower()
        if host in ('youtube.com', 'www.youtube.com', 'music.youtube.com', 'm.youtube.com'):
            vid = (parse_qs(p.query).get('v') or [''])[0] if p.path == '/watch' else ''
        elif host == 'youtu.be':
            vid = p.path.strip('/')
        else: return ''
        return vid if re.fullmatch(r'[A-Za-z0-9_-]{11}', vid) else ''
    except ValueError:
        return ''


def score_title(want, got):
    a, b = norm(want), norm(got)
    if not a or not b:return 0.
    if a == b:return 1.
    t1, t2 = set(a.split()), set(b.split())
    overlap = len(t1 & t2) / max(1, len(t1 | t2))
    sim = SequenceMatcher(None,a,b).ratio()
    return min(1., max(sim*.84, overlap*.9))


def same_record(track, row, *, title=None, artist=None, strong=False):
    if not isinstance(row, dict): return False
    target = clean(title or getattr(track, 'title', ''))
    match_name = row.get('trackName') or row.get('title') or row.get('name') or ''
    best = score_title(target, match_name)
    if best < (.77 if strong else .72): return False
    artist = artist or ''
    record_artist = row.get('artistName') or row.get('artist') or ''
    if isinstance(record_artist, dict):record_artist = record_artist.get('name','')
    if artist and record_artist and score_title(artist, record_artist) < .5: return False
    expected, actual = seconds(getattr(track,'duration',0)), seconds(row.get('duration'))
    if expected and actual:
        tolerance = max(18, round(expected*.17)) if artist else max(12,round(expected*.1))
        if abs(expected-actual) > tolerance: return False
    # Title-only matching must prove either duration or known artist.
    if not artist and not (expected and actual):return False
    return True


def payload(plain=None, synced=None, timed=None):
    """Sanitize provider output, retaining actual timing (never fabricate)."""
    lines = []
    if isinstance(timed,list):
        for row in timed[:1200]:
            if not isinstance(row,dict):continue
            txt = row.get('text')
            t = row.get('start')
            if not isinstance(txt,str) or not txt.strip() or not isinstance(t,(int,float)):continue
            sec = float(t)/1000.0  # LiriQo documents milliseconds.
            if 0 <= sec <= 7200 and len(txt)<1000:lines.append((sec,txt.strip()[:220]))
    if not lines and isinstance(synced,str) and len(synced)<110_000:
        for entry in synced.splitlines()[:1200]:
            m=LRC.match(entry.strip())
            if not m or not m[3]:continue
            sec=int(m[1])*60+float(m[2])
            if 0<=sec<=7200:lines.append((sec,m[3].strip()[:220]))
    lines.sort(key=lambda x:x[0])
    # Keep one entry for repeated export timestamps.
    lines = list(dict.fromkeys(lines))
    plain = plain.strip()[:6000] if isinstance(plain,str) else ''
    if not lines and not plain:return None
    return tuple(lines), plain


def extract_liriqo(result,track,video_id,ids,titles):
    if not isinstance(result,dict) or result.get('error'):return None
    metadata=result.get('metadata') if isinstance(result.get('metadata'),dict) else {}
    actual_video=str(result.get('videoId') or '')
    if video_id and actual_video and actual_video != video_id:return None
    # If matched by URL/video ID, the provider must confirm video ID or metadata.
    confirmed = bool(video_id and actual_video==video_id)
    if not confirmed:
        song = metadata.get('title') or ''
        artist = metadata.get('artist') or ''
        duration = metadata.get('duration')
        check = {'trackName':song,'artistName':artist,'duration':duration}
        confirmed = any(same_record(track,check,title=t,artist=a) for t,a in ids)
        if not confirmed and not ids:
            confirmed = any(same_record(track,check,title=t,strong=True) for t in titles)
    if not confirmed:return None
    candidates = []
    if isinstance(result.get('primary'),dict):candidates.append(result['primary'])
    if isinstance(result.get('tracks'),list):
        candidates += [c for c in result['tracks'][:12] if isinstance(c,dict)]
    for cand in candidates:
        if cand.get('instrumental') or cand.get('isInstrumental'):continue
        # Providers may supply translated/romanized alternatives alongside
        # original lyrics. Never select an explicitly translated variant.
        role = str(cand.get('variant') or cand.get('kind') or cand.get('type') or '').casefold()
        if cand.get('isTranslation') or cand.get('isRomanization') or role in (
                'translation','translated','romanization','romanized','transliteration'):
            continue
        found = payload(cand.get('plain') or cand.get('plainLyrics'),
                        cand.get('lrc') or cand.get('syncedLyrics'),cand.get('timed'))
        if found:return found
    return None


class LyricsHub:
    """One sequential provider session; no retries on 429/403/permission failure."""
    def __init__(self):
        self.cooldown = {'liriqo':0.,'lrclib':0.,'ovh':0.}
        self.last_query = {'liriqo':0.,'lrclib':0.,'ovh':0.}
        self.missing_seen=False
        self.network_seen=False
        self.rate_seen=False
        self.instrumental_seen=False
        self.max_elapsed = max(12,min(28,seconds(os.getenv('BEHANC_LYRICS_SEARCH_BUDGET','20'))))

    async def _get(self,client,provider,url,params=None):
        import httpx
        now=time.monotonic()
        if now < self.cooldown[provider]:
            self.rate_seen=True
            return None
        # LRCLIB explicitly requests sequential lookups spaced >= 200ms.
        gap=.3 if provider=='lrclib' else .15
        await asyncio.sleep(max(0.,gap-(now-self.last_query[provider])))
        self.last_query[provider]=time.monotonic()
        try:
            result=await client.get(url,params=params,follow_redirects=False)
        except (httpx.HTTPError,ValueError,OSError) as exc:
            self.network_seen=True
            LOG.info('lyrics97 %s network error: %s',provider,type(exc).__name__)
            return None
        if result.status_code==429:
            try:retry=max(30,min(86400,int(result.headers.get('retry-after','60'))))
            except (ValueError,TypeError):retry=60
            self.cooldown[provider]=time.monotonic()+retry
            self.rate_seen=True
            return None
        if result.status_code in (401,403):
            self.cooldown[provider]=time.monotonic()+3600
            self.network_seen=True
            return None
        if result.status_code==404:
            self.missing_seen=True
            return None
        if result.status_code!=200 or len(result.content)>MAX_JSON:
            self.network_seen=True
            return None
        try:return result.json()
        except (ValueError,TypeError):
            self.network_seen=True
            return None

    async def fetch(self,track):
        import httpx
        ids,titles=variants(track)
        video=youtube_id(track)
        if not titles:return None,'missing'
        self.missing_seen=self.network_seen=self.rate_seen=self.instrumental_seen=False
        duration=seconds(getattr(track,'duration',0))
        timeout=httpx.Timeout(4.2,connect=1.5)
        headers={'User-Agent':USER_AGENT,'Accept':'application/json'}
        try:
            async with asyncio.timeout(self.max_elapsed):
                async with httpx.AsyncClient(timeout=timeout,headers=headers,follow_redirects=False) as client:
                    # A video ID uniquely identifies the selected YouTube video;
                    # LiriQo can resolve artist/title even if uploader is a label.
                    if os.getenv('BEHANC_LYRICS_LIRIQO','1')!='0':
                        params=({'v':video,'fast':'1'} if video else
                                {'title':ids[0][0],'artist':ids[0][1],'fast':'1'} if ids else
                                {'Q':titles[0],'fast':'1'})
                        liriqo=await self._get(client,'liriqo','https://api.liriqo-alfarrizi.my.id/v1/lyrics',params=params)
                        if liriqo is not None:
                            found=extract_liriqo(liriqo,track,video,ids,titles)
                            if found:
                                LOG.info('lyrics97 match provider=liriqo title=%s',norm(titles[0])[:70])
                                return found,'ready'
                            self.missing_seen=True
                    # LRCLIB database: use structured searches, then text query.
                    searches=[]
                    for title,artist in ids[:2]:
                        searches.append(({'track_name':title,'artist_name':artist},title,artist))
                    if titles:
                        searches.append(({'q':titles[0]},titles[0],''))
                    if len(titles)>1 and not ids:
                        searches.append(({'q':titles[1]},titles[1],''))
                    seen=set()
                    verified_ovh_hints=[]
                    for params,title,artist in searches[:3]:
                        params_key=tuple(params.items())
                        if params_key in seen:continue
                        seen.add(params_key)
                        results=await self._get(client,'lrclib','https://lrclib.net/api/search',params=params)
                        if not isinstance(results,list):continue
                        self.missing_seen=True
                        best=[]
                        for row in results[:20]:
                            if not isinstance(row,dict):continue
                            if not same_record(track,row,title=title,artist=artist):continue
                            if row.get('instrumental'):
                                self.instrumental_seen=True
                                continue
                            # A matching LRCLIB catalog record can correct a
                            # YouTube channel mistaken for the artist. Even if
                            # this record has no text, its metadata may help
                            # lyrics.ovh find the original recording.
                            if (score_title(title,row.get('trackName') or '')>=.9 and
                                row.get('artistName') and
                                duration and seconds(row.get('duration')) and
                                abs(duration-seconds(row.get('duration')))<=max(12,int(duration*.1))):
                                verified_ovh_hints.append((row.get('trackName'),row.get('artistName')))
                            lyric=payload(row.get('plainLyrics'),row.get('syncedLyrics'))
                            if lyric:
                                # exact title, close duration & timed first
                                score=(score_title(title,row.get('trackName') or ''),
                                       1 if lyric[0] else 0,
                                       -abs(duration-seconds(row.get('duration'))) if duration else 0)
                                best.append((score,lyric))
                        if best:
                            best.sort(key=lambda x:x[0],reverse=True)
                            LOG.info('lyrics97 match provider=lrclib title=%s',norm(title)[:70])
                            return best[0][1],'ready'
                    # lyrics.ovh: plain text, for exact title/artist combinations.
                    ovh_candidates=list(dict.fromkeys([*verified_ovh_hints,*ids[:3]]));ovh_seen=set()
                    async def try_ovh(title,artist):
                        code=(norm(title),norm(artist))
                        if not all(code) or code in ovh_seen:return None
                        ovh_seen.add(code)
                        url='https://api.lyrics.ovh/v1/'+quote(artist,safe='')+'/'+quote(title,safe='')
                        data=await self._get(client,'ovh',url)
                        if isinstance(data,dict):
                            lyric=payload(data.get('lyrics'))
                            if lyric:
                                LOG.info('lyrics97 match provider=lyrics.ovh title=%s',norm(title)[:70])
                                return lyric
                        return None
                    for title,artist in ovh_candidates:
                        found=await try_ovh(title,artist)
                        if found:return found,'ready'
                    # Optional Deezer-powered artist/title suggestion via lyrics.ovh.
                    # Only accept the known title *and* plausible duration.
                    suggestion=await self._get(client,'ovh',
                        'https://api.lyrics.ovh/suggest/'+quote(titles[0],safe=''))
                    if isinstance(suggestion,dict):
                        suggestions=suggestion.get('data')
                        if isinstance(suggestions,list):
                            accepted=[]
                            for row in suggestions[:15]:
                                if not isinstance(row,dict):continue
                                rec_artist=(row.get('artist') or {})
                                name=rec_artist.get('name','') if isinstance(rec_artist,dict) else ''
                                song=row.get('title_short') or row.get('title') or ''
                                match={'trackName':song,'artistName':name,'duration':row.get('duration')}
                                # Suggestions are not verified lyrics; require
                                # high title similarity AND near duration.
                                if (duration and seconds(row.get('duration')) and
                                    abs(duration-seconds(row.get('duration')))<=max(10,int(duration*.08)) and
                                    any(score_title(t,song)>=.88 for t in titles)):
                                    accepted.append((max(score_title(t,song) for t in titles),song,name))
                            if accepted:
                                _,song,artist=sorted(accepted,reverse=True)[0]
                                found=await try_ovh(song,artist)
                                if found:return found,'ready'
        except asyncio.TimeoutError:
            self.network_seen=True
            LOG.info('lyrics97 overall search timeout')
        except asyncio.CancelledError:raise
        except Exception as exc:
            self.network_seen=True
            LOG.info('lyrics97 unexpected provider error: %s',type(exc).__name__)
        if self.instrumental_seen:return None,'instrumental'
        if self.missing_seen:return None,'missing'
        if self.rate_seen:return None,'rate'
        return None,'network' if self.network_seen else 'missing'
