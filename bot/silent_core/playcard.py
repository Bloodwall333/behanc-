"""BEHANC v6.29.28: exact user-supplied /play plate, live metadata.

The player plate and fixed white media glyphs come from the user's last photo.
Only album artwork, title, artists, progress and time are drawn. The background
is chosen from eight user-supplied photos already scaled, softened and blurred.
The blue Lyrics control is a real Telegram *inline keyboard* button, never an
image element. Playback, queue, MTProto, voice and track state are untouched.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
import ipaddress
import json
import os
import tempfile
import logging
from pathlib import Path
import random
import re
import secrets
import time
from urllib.parse import urlsplit, parse_qs
import unicodedata

import httpx
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters
from telegram.error import BadRequest, Forbidden, NetworkError, TimedOut
from telegram.ext import CallbackQueryHandler
from .lyrics_bridge import LyricsLookup, extract_lyrics

LOG = logging.getLogger('behanc.silent_core.playcard')
ASSETS = Path(__file__).resolve().parent / 'assets'
PLATE = ASSETS / 'clean_plate.png'
BACKGROUNDS = tuple(ASSETS / f'bg_{n:02d}.jpg' for n in range(1, 9))
W, H = 1536, 768
COVER_BOX = (173, 191, 602, 588)
ALBUM_RADIUS = 39
CB_PREFIX = 'bpc28:'
IMAGE_MAX_BYTES = 5_000_000
ART_HOSTS = ('ytimg.com', 'ggpht.com', 'googleusercontent.com', 'sndcdn.com',
             'scdn.co', 'spotifycdn.com', 'mzstatic.com', 'apple.com',
             'cloudfront.net', 'lastfm.freetls.fastly.net', 'deezer.com')


@dataclass(frozen=True)
class SongData:
    title: str
    artist: str
    duration_seconds: int | None
    elapsed_seconds: int
    cover_url: str | None = None
    explicit: bool | None = None


def _text(value: object, max_chars: int = 110) -> str:
    if not isinstance(value, (str, int, float)):
        return ''
    s = re.sub(r'\s+', ' ', str(value)).strip()
    if not s or not any(unicodedata.category(c)[0] in ('L', 'N') for c in s):
        return ''
    return s[:max_chars]


def _seconds(value) -> int | None:
    try:
        if value is None:
            return None
        n = float(value)
        if not 0 < n < 86400:
            return None
        return int(n)
    except (ValueError, TypeError, OverflowError):
        return None


def _clock(seconds: int | None) -> str:
    if seconds is None:
        return '--:--'
    s = max(0, int(seconds))
    m, sec = divmod(s, 60)
    hr, m = divmod(m, 60)
    return f'{hr}:{m:02d}:{sec:02d}' if hr else f'{m}:{sec:02d}'


def _trusted_cover_url(value: str | None) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        p = urlsplit(value)
        port = p.port
    except ValueError:
        return None
    if p.scheme != 'https' or not p.hostname or port not in (None, 443) or p.username or p.password:
        return None
    host = p.hostname.casefold().rstrip('.')
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    if not any(host == suffix or host.endswith('.' + suffix) for suffix in ART_HOSTS):
        return None
    return value


def _cover_url(track) -> str | None:
    for key in ('thumbnail', 'cover_url', 'thumb', 'thumbnail_url', 'thumb_url',
                'artwork_url', 'artwork', 'image_url', 'cover', 'photo'):
        val = getattr(track, key, None)
        if isinstance(val, dict):
            val = val.get('url')
        if isinstance(val, str):
            url = _trusted_cover_url(val)
            if url:
                return url
    for container in ('info', 'meta', 'metadata'):
        data = getattr(track, container, None)
        if isinstance(data, dict):
            for key in ('thumbnail', 'cover_url', 'thumb', 'artwork_url', 'image_url'):
                url = _trusted_cover_url(data.get(key))
                if url:
                    return url
    # Accurate YouTube cover from the track's real identifier, if present.
    vid = getattr(track, 'video_id', None) or getattr(track, 'id', None)
    if isinstance(vid, str) and re.fullmatch(r'[A-Za-z0-9_-]{11}', vid):
        return f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg'
    track_url = getattr(track, 'url', None) or getattr(track, 'webpage_url', None)
    if isinstance(track_url, str):
        parsed = urlsplit(track_url)
        host = (parsed.hostname or '').casefold().rstrip('.')
        candidate = None
        if host in ('youtube.com','www.youtube.com','m.youtube.com','music.youtube.com'):
            candidate = (parse_qs(parsed.query).get('v') or [None])[0]
        elif host == 'youtu.be':
            candidate = parsed.path.strip('/').split('/')[0]
        if isinstance(candidate,str) and re.fullmatch(r'[A-Za-z0-9_-]{11}',candidate):
            return f'https://i.ytimg.com/vi/{candidate}/hqdefault.jpg'
    return None


def _song_from_track(music, track) -> SongData:
    title = _text(getattr(track, 'title', None) or getattr(track, 'name', None), 140)
    artist_value = (getattr(track, 'artist', None) or getattr(track, 'artists', None)
                    or getattr(track, 'author', None) or getattr(track, 'uploader', None))
    if isinstance(artist_value, (list, tuple)):
        artist_value = ', '.join(_text(v, 50) for v in artist_value if _text(v, 50))
    artist = _text(artist_value, 130)
    duration = _seconds(getattr(track, 'duration', None) or getattr(track, 'duration_seconds', None))
    try:
        if duration and callable(getattr(music, '_play_duration', None)):
            capped = music._play_duration(track)
            duration = _seconds(capped) or duration
    except Exception:
        pass
    elapsed = 0
    try:
        if music and getattr(music, 'current', None) is track and callable(getattr(music, '_elapsed', None)):
            elapsed = max(0, int(music._elapsed()))
    except Exception:
        pass
    if duration is not None:
        elapsed = min(elapsed, duration)
    explicit = getattr(track, 'explicit', None)
    return SongData(title, artist, duration, elapsed, _cover_url(track),
                    explicit if isinstance(explicit, bool) else None)


@lru_cache(maxsize=1)
def _plate() -> Image.Image:
    with Image.open(PLATE) as im:
        if im.size != (W, H):
            raise ValueError('BEHANC play plate dimensions changed')
        return im.convert('RGB')


@lru_cache(maxsize=2)
def _bg(i: int) -> Image.Image:
    if not 0 <= i < len(BACKGROUNDS):
        raise ValueError('background index invalid')
    with Image.open(BACKGROUNDS[i]) as im:
        return im.convert('RGB')


@lru_cache(maxsize=32)
def _font(size: int, bold: bool = False):
    fonts = (['/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
              '/usr/share/fonts/TTF/DejaVuSans-Bold.ttf',
              '/usr/share/fonts/opentype/inter/InterDisplay-Bold.otf'] if bold else
             ['/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
              '/usr/share/fonts/TTF/DejaVuSans.ttf',
              '/usr/share/fonts/opentype/inter/Inter-Regular.otf'])
    for name in fonts:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _fit(draw, text: str, max_width: int, initial: int, minimum: int, bold: bool):
    for size in range(initial, minimum - 1, -1):
        f = _font(size, bold)
        if draw.textbbox((0, 0), text, font=f)[2] <= max_width:
            return text, f
    f = _font(minimum, bold)
    text = text[:140]
    while text and draw.textbbox((0, 0), text + '…', font=f)[2] > max_width:
        text = text[:-1]
    return (text + '…') if text else '', f


def _album_art(raw: bytes | None) -> Image.Image:
    width = COVER_BOX[2] - COVER_BOX[0]
    height = COVER_BOX[3] - COVER_BOX[1]
    if raw:
        try:
            with Image.open(BytesIO(raw)) as image:
                if image.width * image.height > 24_000_000:
                    raise ValueError('huge cover')
                picture = ImageOps.fit(ImageOps.exif_transpose(image).convert('RGB'),
                                       (width, height), method=Image.Resampling.LANCZOS,
                                       centering=(0.5, 0.5))
        except (OSError, ValueError, Image.DecompressionBombError):
            picture = None
    else:
        picture = None
    if picture is None:
        picture = Image.new('RGB', (width, height), (24, 27, 31))
        d = ImageDraw.Draw(picture)
        # Neutral artwork placeholder only when the real cover is unavailable.
        d.ellipse((width//2-37, height//2-37, width//2+37, height//2+37),
                  outline=(105, 110, 116), width=4)
        d.ellipse((width//2-7, height//2-7, width//2+7, height//2+7),
                  fill=(125, 130, 135))
    return picture


def render_song(data: SongData, cover: bytes | None, background_index: int) -> bytes:
    background = _bg(background_index).copy()
    # A dim blurred picture occupies the WHOLE canvas, including vertical inputs.
    if background.size != (W,H):
        background = ImageOps.fit(background, (W,H), Image.Resampling.LANCZOS)
    # Shadow follows the actual outer frame, rather than a rectangular black patch.
    soft = Image.new('L', (W,H), 0)
    sd = ImageDraw.Draw(soft)
    sd.rounded_rectangle((86,132,1451,646), radius=106, fill=177)
    shadow = soft.filter(ImageFilter.GaussianBlur(28))
    background.paste((0,0,0), (0,0,W,H), shadow.point(lambda x: round(x*0.50)))
    # Native user-provided card: retain silver rim, native volume and playback icons.
    alpha = Image.new('L',(W,H),0)
    ad = ImageDraw.Draw(alpha)
    ad.rounded_rectangle((90,134,1448,643), radius=99, fill=237)
    alpha = alpha.filter(ImageFilter.GaussianBlur(1.25))
    background.paste(_plate(), (0,0), alpha)
    art = _album_art(cover)
    # Anti-aliased rounded aperture inside the reference artwork's existing rim.
    ss=4
    mask = Image.new('L', (art.width*ss, art.height*ss), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle((0,0,art.width*ss-1,art.height*ss-1), radius=ALBUM_RADIUS*ss, fill=255)
    mask = mask.resize(art.size, Image.Resampling.LANCZOS)
    background.paste(art, (COVER_BOX[0],COVER_BOX[1]),mask)
    d=ImageDraw.Draw(background)
    # Exactly TWO true metadata fields. Empty fields are marked unavailable,
    # never copied from the stock template.
    title, artist = data.title or 'Título indisponível', data.artist or 'Artista indisponível'
    title,tf = _fit(d,title,638,46,22,True)
    artist,af = _fit(d,artist,695,29,18,False)
    d.text((660,234),title,font=tf,fill=(255,255,255),stroke_width=0)
    d.text((660,289),artist,font=af,fill=(180,180,186))
    if data.explicit is True:
        d.rounded_rectangle((1313,234,1339,257),radius=5,fill=(175,176,182))
        d.text((1320,235),'E',font=_font(17,True),fill=(27,27,31))
    # Elapsed / total and remaining are derived from the same duration object.
    elapsed=max(0,int(data.elapsed_seconds))
    total=data.duration_seconds
    progress = max(0,min(1,elapsed/total)) if total else 0.0
    start,end,y=659,1360,332
    d.rounded_rectangle((start,y,end,y+13),radius=7,fill=(128,132,142))
    if progress>0:
        filled = max(start+8,int(start+(end-start)*progress))
        d.rounded_rectangle((start,y,filled,y+13),radius=7,fill=(247,248,250))
    elif total:
        d.rounded_rectangle((start,y,start+13,y+13),radius=7,fill=(247,248,250))
    left = _clock(elapsed) + ' / ' + _clock(total)
    right = '-' + _clock(max(0,total-elapsed)) if total is not None else '--:--'
    f=_font(22)
    d.text((660,362),left,font=f,fill=(210,210,215))
    tw=d.textbbox((0,0),right,font=f)[2]
    d.text((1361-tw,362),right,font=f,fill=(210,210,215))
    output=BytesIO()
    # 1536x768 JPEG reduces CPU and upload latency vs oversized PNG.
    background.save(output,'JPEG',quality=90,subsampling=0,optimize=True)
    return output.getvalue()


class PlayCardAnnouncer:
    """Scoped adapter around the existing music announcement only."""
    def __init__(self, app, service):
        self.app=app
        self.service=service
        self._last_bg=None
        self._records=OrderedDict()
        self._cover_cache=OrderedDict()
        self._wrapped=False
        self._old_announce=None
        self._last_cache_trim=0.0
        self._lyrics_lookup = LyricsLookup()
        self._pinned = {}  # Chat id -> our own last successfully pinned card
        self._history = OrderedDict()  # Callback token -> safe track metadata
        self._chat_locks = {}
        data_dir = getattr(getattr(service, 'config', None), 'data_dir', None)
        self._state_path = Path(data_dir) / 'playcard_state_v30.json' if data_dir else None
        self._restore_state()

    def _restore_state(self):
        path = self._state_path
        if path is None or not path.is_file() or path.is_symlink():
            return
        try:
            if path.stat().st_size > 90_000:
                return
            doc = json.loads(path.read_text('utf8'))
            if doc.get('version') != 30:
                return
            for chat, mid in (doc.get('pins') or {}).items():
                if isinstance(chat,str) and chat.lstrip('-').isdigit() and isinstance(mid,int) and mid>0:
                    self._pinned[chat] = mid
            now = time.time()
            for token, rec in (doc.get('records') or {}).items():
                if (isinstance(token,str) and re.fullmatch(r'[0-9a-f]{10}',token) and isinstance(rec,dict)
                    and 0 < now-float(rec.get('created',0)) < 86400
                    and isinstance(rec.get('chat'),int) and isinstance(rec.get('message'),int)):
                    self._history[token] = rec
            while len(self._history)>60:
                self._history.popitem(last=False)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            LOG.info('playcard state unreadable kind=%s',type(exc).__name__)

    def _save_state(self):
        path = self._state_path
        if path is None:
            return
        cutoff = time.time() - 86400
        for token,rec in list(self._history.items()):
            if rec.get('created',0) < cutoff:
                self._history.pop(token,None)
        while len(self._history)>60:
            self._history.popitem(last=False)
        doc = {'version':30,'pins':self._pinned,'records':self._history}
        fd = None
        tmp = None
        try:
            path.parent.mkdir(parents=True,exist_ok=True)
            fd,tmp = tempfile.mkstemp(prefix='.bpc30_',dir=path.parent)
            os.fchmod(fd,0o600)
            with os.fdopen(fd,'w',encoding='utf8') as out:
                fd=None
                json.dump(doc,out,ensure_ascii=False,separators=(',',':'))
                out.flush();os.fsync(out.fileno())
            os.replace(tmp,path)
            tmp=None
        except OSError as exc:
            LOG.warning('playcard state write failed kind=%s',type(exc).__name__)
        finally:
            if fd is not None:os.close(fd)
            if tmp is not None:Path(tmp).unlink(missing_ok=True)

    async def _pin_card(self, chat_id, message_id):
        bot=self.app.bot
        if not callable(getattr(bot,'pin_chat_message',None)):
            LOG.warning('playcard pin unavailable bot api method missing chat=%s',chat_id)
            return False
        try:
            await bot.pin_chat_message(chat_id=chat_id,message_id=message_id,
                                       disable_notification=True,read_timeout=12)
        except (BadRequest, Forbidden) as exc:
            LOG.warning('playcard pin failed chat=%s kind=%s reason=%s',chat_id,
                        type(exc).__name__,str(exc)[:140])
            return False
        except (NetworkError,TimedOut,asyncio.TimeoutError) as exc:
            LOG.warning('playcard pin unconfirmed chat=%s kind=%s',chat_id,type(exc).__name__)
            return False
        previous = self._pinned.get(str(chat_id))
        self._pinned[str(chat_id)] = message_id
        self._save_state()
        if previous and previous != message_id:
            try:
                await bot.unpin_chat_message(chat_id=chat_id,message_id=previous,read_timeout=12)
                LOG.info('playcard prior card unpinned chat=%s old=%s new=%s',chat_id,previous,message_id)
            except (BadRequest,Forbidden,TimedOut,NetworkError) as exc:
                LOG.warning('playcard previous unpin failed chat=%s old=%s kind=%s',
                            chat_id,previous,type(exc).__name__)
        LOG.info('playcard pin confirmed chat=%s new=%s',chat_id,message_id)
        return True

    def _next_background(self):
        alternatives=[i for i in range(len(BACKGROUNDS)) if i != self._last_bg]
        selected=random.choice(alternatives)
        self._last_bg=selected
        return selected

    async def _fetch_cover(self,url):
        if not url:
            return None
        saved=self._cover_cache.get(url)
        if saved is not None:
            self._cover_cache.move_to_end(url)
            return saved
        try:
            async with httpx.AsyncClient(follow_redirects=False,trust_env=False,
                timeout=httpx.Timeout(connect=3, read=4,write=3,pool=2),
                limits=httpx.Limits(max_connections=1,max_keepalive_connections=0)) as client:
                async with client.stream('GET',url,headers={'Accept':'image/jpeg,image/png,image/webp'}) as res:
                    res.raise_for_status()
                    if not res.headers.get('content-type','').lower().startswith('image/'):
                        return None
                    raw=bytearray()
                    async for part in res.aiter_bytes(128*1024):
                        raw.extend(part)
                        if len(raw)>IMAGE_MAX_BYTES:
                            return None
                    data=bytes(raw)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            LOG.info('cover inaccessible type=%s',type(exc).__name__)
            return None
        self._cover_cache[url]=data
        self._cover_cache.move_to_end(url)
        while len(self._cover_cache)>8:
            self._cover_cache.popitem(last=False)
        return data

    def _remember(self, chat_id: int, msg_id: int, track):
        key=secrets.token_hex(5)
        now=time.monotonic()
        self._records[key]=(chat_id,msg_id,track,now)
        while self._records and (len(self._records)>40 or now-next(iter(self._records.values()))[-1]>2*3600):
            self._records.popitem(last=False)
        return key

    async def _lyrics_for(self, track, metadata=None):
        """Fetch real lyrics from the track, existing adapters, then LRCLIB.

        Never interpret a successful HTTP response alone as usable lyrics.
        The callback is tied to immutable card metadata rather than the most
        recent track, so changing songs does not change the target.
        """
        if track is not None:
            for field in ('lyrics','lyrics_text','lyric','lyrics_data','caption_lyrics'):
                value=getattr(track,field,None)
                text=LyricsLookup._usable(extract_lyrics(value))
                if text:
                    LOG.info('lyrics resolved source=track_field field=%s',field)
                    return text
            for container in ('metadata','meta','info','provider_data'):
                value=getattr(track,container,None)
                text=LyricsLookup._usable(extract_lyrics(value))
                if text:
                    LOG.info('lyrics resolved source=track_metadata field=%s',container)
                    return text
            music=getattr(self.service,'music',None)
            objs=(getattr(music,'lyrics',None),getattr(music,'_lyrics',None),
                  getattr(music,'lyrics_engine',None),getattr(music,'media',None),music)
            local_attempts=0
            for obj in objs:
                if obj is None:
                    continue
                for method in ('get_lyrics','fetch_lyrics','lyrics_for_track',
                               'search_lyrics','lookup_lyrics','get_song_lyrics'):
                    fn=getattr(obj,method,None)
                    if not callable(fn):
                        continue
                    if local_attempts >= 3:
                        break
                    local_attempts += 1
                    try:
                        if asyncio.iscoroutinefunction(fn):
                            result=await asyncio.wait_for(fn(track),timeout=4)
                        else:
                            result=await asyncio.wait_for(asyncio.to_thread(fn,track),timeout=4)
                        value=LyricsLookup._usable(extract_lyrics(result))
                        if value:
                            LOG.info('lyrics resolved source=existing_provider method=%s',method)
                            return value
                        LOG.info('lyrics existing_provider_no_text method=%s',method)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        LOG.info('lyrics provider_error method=%s type=%s',method,type(exc).__name__)
        if not metadata:
            return None
        title=str(metadata.get('title','') or '').strip()
        artist=str(metadata.get('artist','') or '').strip()
        duration=metadata.get('duration')
        if not title:
            return None
        pairs=[]
        # YouTube uploads often put "Artist - Song" in the title while the
        # channel name (not the singer) is the "artist" field.
        for separator in (' - ', ' – ', ' — ', ' | '):
            if separator in title:
                performer,song=title.split(separator,1)
                if 2<=len(performer.strip())<=90 and 2<=len(song.strip())<=140:
                    pairs.append((song.strip(),performer.strip()))
                break
        if artist:
            pairs.append((title,artist))
            # A named collaboration in the channel may use multiple artists.
            for part in re.split(r'\s*(?:,|&|\bfeat\.?\b|\bft\.?\b)\s*',artist):
                if part.strip() and part.strip()!=artist:
                    pairs.append((title,part.strip()))
        attempted=set()
        for song,performer in pairs[:4]:
            key=(song.casefold(),performer.casefold())
            if key in attempted:
                continue
            attempted.add(key)
            result=await self._lyrics_lookup.get(song,performer,duration)
            if result:
                LOG.info('lyrics resolved source=lrclib')
                return result
        LOG.info('lyrics exhausted candidate_pairs=%s',len(attempted))
        return None

    async def lyrics_callback(self,update,context):
        q=getattr(update,'callback_query',None)
        if q is None or not str(getattr(q,'data','') or '').startswith(CB_PREFIX):
            return
        key=(q.data or '')[len(CB_PREFIX):]
        msg=getattr(q,'message',None)
        chat_id=getattr(getattr(msg,'chat',None),'id',None)
        msg_id=getattr(msg,'message_id',None)
        record=self._records.get(key)
        metadata=self._history.get(key)
        valid = (metadata is not None and metadata.get('chat')==chat_id and
                 metadata.get('message')==msg_id and time.time()-metadata.get('created',0)<86400)
        if not valid and record is not None:
            valid = record[0]==chat_id and record[1]==msg_id
            if valid:
                snap=_song_from_track(getattr(self.service,'music',None),record[2])
                metadata={'title':snap.title,'artist':snap.artist,'duration':snap.duration_seconds}
        # Answer before any provider request; callback query identifiers expire quickly.
        try:
            if valid:
                await q.answer()
            else:
                await q.answer('Lyrics unavailable for this old card.',show_alert=True)
        except (BadRequest,TimedOut,NetworkError) as exc:
            LOG.info('lyrics callback answer unavailable type=%s',type(exc).__name__)
        if not valid:
            return
        try:
            try:
                lyrics=await asyncio.wait_for(
                    self._lyrics_for(record[2] if record else None,metadata), timeout=28)
            except asyncio.TimeoutError:
                LOG.warning('lyrics aggregate timeout chat=%s',chat_id)
                lyrics=None
            content=lyrics or 'Lyrics not available from the configured sources for this recording.'
            await context.bot.send_message(chat_id=chat_id,text=content,
                reply_parameters=ReplyParameters(message_id=msg_id,allow_sending_without_reply=True),
                read_timeout=18,write_timeout=20)
            LOG.info('lyrics sent chat=%s message=%s available=%s',chat_id,msg_id,bool(lyrics))
        except asyncio.CancelledError:
            raise
        except (BadRequest,TimedOut,NetworkError,Forbidden) as exc:
            # Only a definite deleted reply target warrants a second attempt.
            if isinstance(exc,BadRequest) and 'replied' in str(exc).lower() and 'not found' in str(exc).lower():
                await context.bot.send_message(chat_id=chat_id,text=content,
                    read_timeout=18,write_timeout=20)
            else:
                LOG.warning('lyrics delivery failed chat=%s kind=%s',chat_id,type(exc).__name__)

    async def announce(self, track):
        """Announce a Telegraph preview; no static media render."""
        from .music_telegraph import announce_music
        return await announce_music(self, track)

    def wrap_music_announcer(self):
        if self._wrapped:
            return 'already_wrapped'
        music=getattr(self.service,'music',None)
        tele=getattr(music,'_telegraph',None)
        old=getattr(tele,'announce',None)
        if not callable(old):
            LOG.warning('playcard not installed: music telegraph announce hook missing')
            return 'unknown_music_announce_hook'
        self._old_announce=old

        async def wrapped(track,*args,**kwargs):
            try:
                return await self.announce(track)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Do not send Telegraph; preserve voice/queue even if card fails.
                LOG.exception('playcard announce failed kind=%s',type(exc).__name__)
                return None
        tele.announce=wrapped
        self._wrapped=True
        return 'playcard_replaced_telegraph'


def install_handlers(app,service,announcer: PlayCardAnnouncer):
    # Only install a callback if the verified music announcement point exists.
    # The user's older v27 handler is not installed after source upgrade/restart.
    result=announcer.wrap_music_announcer()
    if result=='playcard_replaced_telegraph':
        app.add_handler(CallbackQueryHandler(announcer.lyrics_callback,
                        pattern=r'^bpc28:[0-9a-f]{10}$'),group=-1_200_100)
    return result
