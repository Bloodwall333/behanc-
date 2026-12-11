"""BEHANC v6.28.97: verified multi-source lyric lookup and async delivery.

No changes to the voice engine, FFmpeg/native driver, Telegram sessions or DB.
Only messages the bot explicitly registered in this module may be deleted.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from bisect import bisect_right
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import html
import logging
import os
import re
import secrets
import time
import unicodedata

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import BadRequest, Forbidden, RetryAfter

LOG = logging.getLogger('behanc.play95')
TIMED = re.compile(r'^\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\]\s*(.+?)\s*$')
P95_CALLBACK = re.compile(r'^b95:(l|t):([0-9a-f]{12})$')


def _lead_seconds():
    """Anticipate each LRC line. Configure 0-3000 milliseconds."""
    try:
        millis = int(os.environ.get('BEHANC_LYRICS_LEAD_MS', '1350'))
    except (TypeError, ValueError):
        millis = 1350
    return max(0, min(3000, millis)) / 1000.0


# A single Telegram message is edited: balance promptness and flood limits.
# Do not scroll the lyric message on every spoken syllable. Group a set of
# consecutive LRC lines into readable panels. Edits remain flood controlled.
SYNC_MIN_EDIT_SECONDS = 3.50


def _panel_seconds():
    try:
        raw = float(os.environ.get('BEHANC_LYRICS_PANEL_SECONDS', '9.5'))
    except (ValueError, TypeError):
        raw = 9.5
    return max(7.0, min(14.0, raw))


def _lyric_panels(lines, min_seconds=None):
    """Consecutive, non-overlapping windows with adaptive line density.

    Fast verses get more lines in one panel; slow verses get fewer. A gap
    above three seconds naturally closes the current panel when readable.
    """
    if not lines:
        return ()
    target = _panel_seconds() if min_seconds is None else max(4.0, float(min_seconds))
    output = []
    start = 0
    for i in range(1, len(lines)):
        since = lines[i][0] - lines[start][0]
        gap = lines[i][0] - lines[i-1][0]
        count = i-start
        # 3-7 lines / 7-14 seconds. A long instrumental break closes the panel.
        finish = ((count >= 3 and since >= target) or
                  (count >= 2 and gap >= 3.7 and since >= target*.85) or
                  (count >= 18 and since >= target*.85))
        if finish:
            output.append((start, i))
            start = i
    output.append((start, len(lines)))
    return tuple(output)


def _panel_index(panels, lines, elapsed, lead=1.35):
    if not panels:
        return -1
    starts=[lines[start][0] for start, _ in panels]
    return max(0, bisect_right(starts, max(0.0,float(elapsed)) + max(0.0,float(lead))) - 1)




def _norm(raw):
    value=unicodedata.normalize('NFKD', str(raw or '')).casefold()
    value=''.join(ch for ch in value if not unicodedata.combining(ch))
    value=re.sub(r'\([^)]*(?:official|video|lyrics|audio|remaster)[^)]*\)', ' ',value)
    return re.sub(r'[^a-z0-9]+',' ',value).strip()


def _seconds(raw):
    try:return int(float(raw))
    except (TypeError,ValueError):return 0


# YouTube frequently provides a channel name rather than the recording artist.
# Removing presentation suffixes does not change the original song metadata.
_DECOR = re.compile(
    r"\s*[\[(](?:official|lyrics?|audio|video|visualiz(?:er|er|ador)|remaster|"
    r"4k|hd|mv|clipe|prod\.?|produced by|visualizer|music video|full song)"
    r"[^\])]*[\])]", re.I)
_END = re.compile(r"\s+(?:\||//)\s+(?:official|video|lyrics?|audio|visualizer).*$", re.I)
_FEATURE = re.compile(r"\s+(?:ft\.?|feat\.?|featuring)\s+.+$",re.I)


def _clean_name(raw):
    value = str(raw or '').strip()[:160]
    value = _DECOR.sub(' ',value)
    value = _END.sub('',value)
    return re.sub(r'\s+',' ',value).strip(' -|[]()')


def _identities(track):
    """Produce careful track/artist candidates without assuming uploader=artist."""
    title=_clean_name(getattr(track,'title',''))
    artist=_clean_name(getattr(track,'artist',''))
    artist=re.sub(r'(?i)\s*[-–]\s*topic$', '', artist).strip()
    artist=re.sub(r'(?i)vevo$', '', artist).strip() or artist
    unknown=not artist or _norm(artist) in ('unknown','unknown artist','various artists','youtube','music')
    found=[];seen=set()
    def add(t,a):
        t=_clean_name(t);a=_clean_name(a)
        if not t or not a:return
        key=(_norm(t),_norm(a))
        if not all(key) or key in seen:return
        seen.add(key);found.append((t,a))
    # Interpret 'Artist - Title', ubiquitous in YouTube and SoundCloud search.
    split=re.split(r'\s+[-–—]\s+',title,maxsplit=1)
    if len(split)==2 and 2<=len(split[0])<=90 and len(split[1])>=2:
        a,t=split
        add(t,a)
        no_feature=_FEATURE.sub('',t).strip()
        if no_feature!=t:add(no_feature,a)
    if not unknown:add(title,artist)
    # Avoid guessing new artists. Title-only searches below may still succeed
    # if the recorded title matches and the duration is plausible.
    return found[:4], list(dict.fromkeys([x for x in [split[-1] if len(split)==2 else title,title] if x]))[:2]


def _matching_record(track_title, track_duration, item, artist='', title_only=False):
    if not _candidate_matches(track_title,track_duration,item):return False
    if artist and not title_only:
        recorded_artist=_norm(item.get('artistName') or '')
        wanted=_norm(artist)
        if recorded_artist and wanted and recorded_artist != wanted:
            wa=set(wanted.split());ra=set(recorded_artist.split())
            if len(wa&ra)==0 and SequenceMatcher(None,wanted,recorded_artist).ratio()<.63:
                return False
    if title_only:
        # A broad lookup must not select a different recording sharing a title.
        recorded=_seconds(item.get('duration'))
        duration=_seconds(track_duration)
        if not duration or not recorded:return False
        if abs(duration-recorded)>max(12,round(duration*.10)):return False
    return True

def _candidate_matches(track_title, track_duration, item):
    if not isinstance(item,dict) or item.get('instrumental'):
        return False
    title=_norm(item.get('trackName') or item.get('name'))
    wanted=_norm(track_title)
    if not title or not wanted:
        return False
    words=set(wanted.split());other=set(title.split())
    # Exact title or nearly identical title, never unrelated search hits.
    if not (title==wanted or (len(words & other)/max(1,len(other)) >= .82 and
             SequenceMatcher(None,title,wanted).ratio()>=.67)):
        return False
    recorded=_seconds(item.get('duration'))
    duration=_seconds(track_duration)
    if duration and recorded and abs(duration-recorded)>max(20,int(duration*.20)):
        return False
    return True


def _lyrics_payload(item):
    if not isinstance(item,dict) or item.get('instrumental'):
        return None
    synced=item.get('syncedLyrics')
    plain=item.get('plainLyrics')
    lines=[]
    if isinstance(synced,str) and len(synced)<110_000:
        for line in synced.splitlines()[:1200]:
            m=TIMED.match(line.strip())
            if m:
                sec=int(m[1])*60+float(m[2])
                if 0<=sec<=7200:
                    lines.append((sec,m[3][:220]))
        lines.sort(key=lambda x:x[0])
    if not lines and not (isinstance(plain,str) and plain.strip()):
        return None
    return (tuple(lines), (plain.strip()[:6000] if isinstance(plain,str) else ''))


def _html_cut(value, budget):
    # Binary-search the raw string, then escape: never truncate through an entity.
    value=str(value)
    low,high=0,len(value)
    while low<high:
        mid=(low+high+1)//2
        if len(html.escape(value[:mid]))<=budget:low=mid
        else:high=mid-1
    return html.escape(value[:low])


def _line_index(lines, elapsed, lead=1.35):
    """Return the current line early enough for the Telegram client to render."""
    if not lines:
        return -1
    lead = max(0.0, min(3.0, float(lead)))
    return bisect_right([stamp for stamp, _ in lines], float(elapsed) + lead) - 1


def _stamp(secs):
    minutes, seconds = divmod(max(0, int(secs)), 60)
    return f'{minutes:02d}:{seconds:02d}'


def _lyric_body(track, lyrics, elapsed, lead=1.35):
    """Stable panels that leave enough time to read whole phrases."""
    lines, plain = lyrics
    if lines:
        panels = _lyric_panels(lines)
        pidx = _panel_index(panels, lines, elapsed, lead)
        start, end = panels[pidx]
        title = _html_cut(str(track.title), 240)
        out = ['<b>Lyrics</b>  ·  <i>' + title + '</i>']
        out.append('<code>'+_stamp(lines[start][0])+' — '+_stamp(lines[end-1][0])+'</code>')
        out.append('')
        for stamp, word in lines[start:end]:
            out.append('<code>'+_stamp(stamp)+'</code>  '+_html_cut(word, 160))
        if end<len(lines):
            out.extend(('', '<i>A seguir</i>  <code>'+_stamp(lines[end][0])+'</code>  '+_html_cut(lines[end][1],350)))
        # This tuple index identifies a whole panel, not each individual line.
        return '\n'.join(out), pidx
    return 'Lyrics · '+_html_cut(str(track.title),240)+'\n\n'+_html_cut(plain,3500), -1


@dataclass
class Card:
    track: object
    chat: int
    message_id: int
    token: str
    page_url: str
    mode: str='track'
    lyric_index: int=-999
    last_edit: float=0.0
    mode_epoch: int=0
    update_lock: asyncio.Lock=field(default_factory=asyncio.Lock, repr=False)


class PlayControl:
    def __init__(self, integration):
        self.integration=integration
        self.bot=integration.r.bot
        self.music=integration.m
        self.lock=asyncio.Lock()
        self.delete_gate=asyncio.Lock()
        self.last_delete=0.0
        self.delete_deadline=0.0
        self.card=None
        self.pending={}          # (chat, message_id) -> user_id, every search independent
        self.queue_notices={}    # id(actual deque track) -> bot-owned message
        self.jobs=set()
        self.lyrics_cache=OrderedDict()
        self.lyrics_tasks={}
        self.lyrics_limit=asyncio.Semaphore(1)
        self.closed=False
        self.last_lyrics_error=0.0
        self.lyrics_status={}  # distinct: searching, ready, missing, network, rate
        self.lyrics_waiters=set()
        self.lyrics_retry_after=0.0
        self.lyric_lead = _lead_seconds()
        self.carry_lyrics = False  # A new track must never reuse the old lyrics.

    def spawn(self, coro, name):
        if self.closed:
            coro.close()
            return None
        t=asyncio.create_task(coro,name=name)
        self.jobs.add(t)
        def done(f):
            self.jobs.discard(f)
            if not f.cancelled():
                try:f.result()
                except Exception as exc:LOG.warning('%s failed: %s',name,type(exc).__name__)
        t.add_done_callback(done)
        return t

    async def _delete(self, chat, message_id):
        if not isinstance(chat,int) or not isinstance(message_id,int) or chat>=0 or message_id<=0:
            return
        async with self.delete_gate:
            now=time.monotonic()
            if now<self.delete_deadline:return
            # Keep deletions of four queued searches from hitting Telegram at
            # the same instant. Never retry after Telegram imposes a 429.
            await asyncio.sleep(max(0.0,.45-(now-self.last_delete)))
            self.last_delete=time.monotonic()
            try:
                await self.bot.delete_message(chat_id=chat,message_id=message_id)
            except (BadRequest,Forbidden):
                pass
            except RetryAfter as exc:
                v=getattr(exc,'retry_after',1)
                try:seconds=v.total_seconds() if hasattr(v,'total_seconds') else float(v)
                except (TypeError,ValueError):seconds=60
                self.delete_deadline=time.monotonic()+max(1,seconds)
            except Exception as exc:
                LOG.debug('notice delete unavailable: %s',type(exc).__name__)

    @staticmethod
    def _mid(msg):
        try: return int(msg.message_id)
        except (AttributeError,TypeError,ValueError):return None

    async def search_notice(self,chat,user,msg):
        mid=self._mid(msg)
        if not mid:return
        key=(int(chat),mid)
        async with self.lock:
            self.pending[key]=int(user)
        # Search menus never replace each other, including four from one user.
        self.spawn(self._expire_search(key,105),'play95_search_ttl')

    def is_search_current(self,chat,user,msg):
        return self.pending.get((int(chat),self._mid(msg)))==int(user)

    async def _expire_search(self,key,delay):
        await asyncio.sleep(delay)
        async with self.lock:
            owner=self.pending.pop(key,None)
        if owner is not None:await self._delete(*key)

    async def queue_notice(self,chat,user,actual_track,msg):
        if actual_track is None or not self._mid(msg):return
        key=(int(chat),self._mid(msg));tid=id(actual_track)
        async with self.lock:
            if self.pending.get(key)==int(user):self.pending.pop(key,None)
            self.queue_notices[tid]=(int(chat),self._mid(msg),time.monotonic())
        # Queued requests can wait for other songs: remove status without
        # touching queued tracks, user messages or other active search menus.
        self.spawn(self._expire_notice(tid,18),'play95_queue_notice_ttl')

    async def _expire_notice(self,tid,delay):
        await asyncio.sleep(delay)
        async with self.lock:
            rec=self.queue_notices.pop(tid,None)
        if rec:await self._delete(rec[0],rec[1])

    async def playback_started(self,track):
        self.prefetch(track)
        async with self.lock:
            rec=self.queue_notices.pop(id(track),None)
        if rec:self.spawn(self._delete(rec[0],rec[1]),'play95_started_status_cleanup')

    @staticmethod
    def _keyboard(token,mode='track'):
        if mode=='lyrics':
            return InlineKeyboardMarkup([[InlineKeyboardButton('Track',callback_data='b95:t:'+token,style='primary')]])
        return InlineKeyboardMarkup([[InlineKeyboardButton('Lyrics',callback_data='b95:l:'+token,style='success')]])

    @staticmethod
    def _track_html(url):
        return '<a href="'+html.escape(url,quote=True)+'">Track</a>'

    @staticmethod
    def _preview(url):
        return LinkPreviewOptions(is_disabled=False,url=url,prefer_large_media=True,show_above_text=True)

    async def bind(self,track,msg,url,token):
        mid=self._mid(msg)
        if not mid or self.closed or self.music.current is not track:return False
        chat=getattr(msg,'chat_id',None)
        if not isinstance(chat,int):return False
        card=Card(track,chat,mid,token,url)
        async with self.lock:
            old=self.card
            if self.music.current is not track or self.closed:return False
            if old and old.mode=='lyrics':self.carry_lyrics=True
            if old and old is not card:old.mode_epoch+=1
            self.card=card
            activate=self.carry_lyrics
            self.carry_lyrics=False
        if old and old.chat==chat and old.message_id!=mid:
            self.spawn(self._delete(old.chat,old.message_id),'play95_old_card')
        if activate:
            # Rebind exclusively to the *new track* and new message/token.
            if self._get(track):
                self.spawn(self._enter_lyrics(card,self._get(track)),'play100_next_lyrics')
            else:
                self.prefetch(track)
                if card.token not in self.lyrics_waiters:
                    self.lyrics_waiters.add(card.token)
                    self.spawn(self._await_and_show(card),'play100_next_lyrics_waiter')
        return True

    async def new_card(self,track):
        if self.music.current is not track or self.closed:return None
        self.prefetch(track)
        url=track.url
        # Only the literal word Track appears below the banner.
        token=secrets.token_hex(6)
        msg=await self.bot.send_message(
            self.music.chat_id,self._track_html(url),parse_mode='HTML',
            link_preview_options=self._preview(url),
            reply_markup=self._keyboard(token),
        )
        if not await self.bind(track,msg,url,token):
            self.spawn(self._delete(msg.chat_id,msg.message_id),'play95_stale_card')
            return None
        return msg

    async def set_page(self,track,url):
        if not isinstance(url,str) or not url.startswith('https://telegra.ph/'):
            return False
        async with self.lock:
            card=self.card
            if not card or card.track is not track or self.music.current is not track:return False
            card.page_url=url
            mode=card.mode
        if mode!='track':return False
        async with card.update_lock:
            if self.card is not card or self.music.current is not track or card.mode!='track':
                return False
            try:
                await self.bot.edit_message_text(chat_id=card.chat,message_id=card.message_id,
                    text=self._track_html(url),parse_mode='HTML',
                    link_preview_options=self._preview(url),
                    reply_markup=self._keyboard(card.token))
                return True
            except (BadRequest,Forbidden,RetryAfter) as exc:
                LOG.debug('Telegraph card edit unavailable (%s)',type(exc).__name__)
                return False

    async def finished(self,track):
        async with self.lock:
            card=self.card
            if card and card.track is track:
                self.carry_lyrics = card.mode == 'lyrics'
                card.mode_epoch+=1  # Invalidate pending timed edits before track changes.
                self.card=None
            else:card=None
            rec=self.queue_notices.pop(id(track),None)
        if rec:self.spawn(self._delete(rec[0],rec[1]),'play95_finish_notice')
        if card:self.spawn(self._delete(card.chat,card.message_id),'play95_finish_card')

    async def _fetch(self,track):
        """Multiple verified lyric providers, never on the audio critical path."""
        from .lyrics97 import LyricsHub
        if self.closed:
            return None
        key = self._key(track)
        self.lyrics_status[key] = 'searching'
        hub = getattr(self, '_lyrics97_hub', None)
        if hub is None:
            hub = LyricsHub()
            self._lyrics97_hub = hub
        try:
            async with self.lyrics_limit:
                found, status = await hub.fetch(track)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.info('lyrics97 resolver error: %s', type(exc).__name__)
            found, status = None, 'network'
        self.lyrics_status[key] = status
        return found

    @staticmethod
    def _key(track):
        return (str(getattr(track,'url',''))[:320],
                str(getattr(track,'title',''))[:160].casefold(),
                str(getattr(track,'artist',''))[:110].casefold(),
                _seconds(getattr(track,'duration',0)))

    def prefetch(self,track):
        key=self._key(track);now=time.monotonic()
        cached=self.lyrics_cache.get(key)
        if cached and cached[0]>now:return
        if key in self.lyrics_tasks:return
        if len(self.lyrics_cache)>32:
            self.lyrics_cache=OrderedDict((k,v) for k,v in self.lyrics_cache.items() if v[0]>now)
        async def run():
            result=await self._fetch(track)
            status=self.lyrics_status.get(key,'ready' if result else 'missing')
            ttl=3600 if result else (45 if status=='missing' else 8 if status=='network' else 30)
            self.lyrics_cache[key]=(time.monotonic()+ttl,result)
            self.lyrics_cache.move_to_end(key)
            while len(self.lyrics_cache)>64:self.lyrics_cache.popitem(last=False)
        task=self.spawn(run(),'play95_prefetch_lyrics')
        if task:
            self.lyrics_tasks[key]=task
            task.add_done_callback(lambda t:self.lyrics_tasks.pop(key,None))

    def _get(self,track):
        item=self.lyrics_cache.get(self._key(track))
        return item[1] if item and item[0]>time.monotonic() else None

    def _is_current(self,card,query):
        if self.card is not card or self.music.current is not card.track:return False
        if getattr(query,'message',None) is None:return False
        msg=query.message
        return int(getattr(msg,'message_id',0))==card.message_id and int(getattr(msg,'chat_id',0))==card.chat

    async def _enter_lyrics(self,card,lyrics):
        if not lyrics or self.closed:return False
        async with self.lock:
            if (self.card is not card or self.music.current is not card.track or card.mode=='lyrics'):
                return False
            old=card.mode
            card.mode='lyrics';card.mode_epoch+=1;epoch=card.mode_epoch
        async with card.update_lock:
            if self.closed or self.card is not card or card.mode_epoch!=epoch or self.music.current is not card.track:
                return False
            try:
                text,idx=_lyric_body(card.track,lyrics,self.music._elapsed(),self.lyric_lead)
                await self.bot.edit_message_text(chat_id=card.chat,message_id=card.message_id,
                    text=text,parse_mode='HTML',disable_web_page_preview=True,
                    reply_markup=self._keyboard(card.token,'lyrics'))
                card.lyric_index=idx;card.last_edit=time.monotonic()
            except (BadRequest,Forbidden,RetryAfter) as exc:
                async with self.lock:
                    if self.card is card and card.mode_epoch==epoch:card.mode=old
                LOG.info('play99 lyrics edit failed: %s',type(exc).__name__)
                return False
        if not self.closed:self.spawn(self._sync(card,epoch),'play97_timed_lyrics')
        return True

    async def _await_and_show(self,card):
        # A click during prefetch schedules ONE waiter and updates the same
        # pinned Track card once a verified result arrives.
        try:
            task=self.lyrics_tasks.get(self._key(card.track))
            if task is not None:
                await asyncio.wait_for(asyncio.shield(task),timeout=30)
            lyrics=self._get(card.track)
            if lyrics and self.card is card and self.music.current is card.track:
                await self._enter_lyrics(card,lyrics)
        except asyncio.TimeoutError:
            LOG.info('play96 lyrics prefetch exceeded waiter timeout')
        except asyncio.CancelledError:raise
        except Exception as exc:
            LOG.info('play96 lyrics waiter failed: %s',type(exc).__name__)
        finally:
            self.lyrics_waiters.discard(card.token)

    async def callback(self,update,context):
        q=update.callback_query
        match=P95_CALLBACK.fullmatch(str(getattr(q,'data',''))) if q else None
        if not match:return
        cmd,token=match.groups()
        async with self.lock:
            card=self.card
            if not card or card.token!=token or not self._is_current(card,q):card=None
        if not card:
            await q.answer('This track is no longer active.',show_alert=True)
            return
        if cmd=='l':
            lyrics=self._get(card.track)
            if lyrics is not None:
                await q.answer()
                await self._enter_lyrics(card,lyrics)
                return
            key=self._key(card.track)
            cached=self.lyrics_cache.get(key)
            if cached and cached[0]>time.monotonic():
                status=self.lyrics_status.get(key,'missing')
                notice={
                    'missing':'No verified lyrics found for this track.',
                    'instrumental':'Instrumental track: no sung lyrics available.',
                    'network':'Lyrics service unavailable. Try again shortly.',
                    'rate':'Lyrics provider rate limited. Try again later.'
                }.get(status,'Lyrics unavailable. Try again shortly.')
                await q.answer(notice,show_alert=True)
                return
            self.prefetch(card.track)
            if card.token not in self.lyrics_waiters:
                self.lyrics_waiters.add(card.token)
                self.spawn(self._await_and_show(card),'play97_deliver_lyrics_when_ready')
            await q.answer('Searching for lyrics. The Track card will update automatically.',show_alert=False)
            return
        await q.answer()
        # Serialize Track/Lyrics transitions with the timed updates.
        async with card.update_lock:
            async with self.lock:
                if not self._is_current(card,q) or card.mode!='lyrics':return
                card.mode='track';card.mode_epoch+=1
            try:
                await self.bot.edit_message_text(chat_id=card.chat,message_id=card.message_id,
                    text=self._track_html(card.page_url),parse_mode='HTML',
                    link_preview_options=self._preview(card.page_url),
                    reply_markup=self._keyboard(card.token,'track'))
            except (BadRequest,Forbidden,RetryAfter) as exc:
                LOG.info('play99 return to Track failed: %s',type(exc).__name__)
                async with self.lock:
                    if self.card is card:card.mode='lyrics'

    async def _sync(self, card, epoch):
        """Schedule line changes ahead of their LRC timestamp, with flood control.

        No 3-second polling and no blanket 8-second lockout. Never retry
        immediately on 429. A 3-line lookahead compensates for client latency.
        """
        while not self.closed:
            if (self.card is not card or card.mode!='lyrics' or card.mode_epoch!=epoch
                or self.music.current is not card.track):
                return
            lyrics=self._get(card.track)
            if not lyrics or not lyrics[0]:return
            elapsed=max(0.0, float(self.music._elapsed()))
            lines=lyrics[0]
            panels=_lyric_panels(lines)
            idx=_panel_index(panels,lines,elapsed,self.lyric_lead)
            if idx!=card.lyric_index:
                # Apply a small interval only between edits; the *lookahead*
                # ensures the next line is already visible during this wait.
                remaining=SYNC_MIN_EDIT_SECONDS-(time.monotonic()-card.last_edit)
                if remaining > 0:
                    await asyncio.sleep(min(remaining, 0.5))
                    continue
                rate_wait = 0.0
                async with card.update_lock:
                    if (self.closed or self.card is not card or card.mode!='lyrics'
                        or card.mode_epoch!=epoch or self.music.current is not card.track):
                        return
                    elapsed=max(0.0,float(self.music._elapsed()))
                    text,idx=_lyric_body(card.track,lyrics,elapsed,self.lyric_lead)
                    if idx==card.lyric_index:continue
                    try:
                        await self.bot.edit_message_text(
                            chat_id=card.chat,message_id=card.message_id,
                            text=text,parse_mode='HTML',disable_web_page_preview=True,
                            reply_markup=self._keyboard(card.token,'lyrics'))
                        card.lyric_index=idx
                        card.last_edit=time.monotonic()
                    except RetryAfter as exc:
                        value=getattr(exc,'retry_after',5)
                        try:delay=value.total_seconds() if hasattr(value,'total_seconds') else float(value)
                        except (TypeError,ValueError):delay=5.0
                        LOG.warning('play99 lyrics Telegram flood wait %.1fs',delay)
                        rate_wait=max(1.0,delay)
                    except (BadRequest,Forbidden) as exc:
                        LOG.info('play99 timed edit stopped: %s',type(exc).__name__)
                        return
                if rate_wait:
                    # Do not hold update_lock during Telegram's cooldown.
                    await asyncio.sleep(rate_wait)
                continue
            # Wake shortly before the next line's *early* threshold; avoid
            # ticking the Telegram API while waiting.
            next_index=idx+1
            if next_index<len(panels):
                next_start=panels[next_index][0]
                seconds_until=lines[next_start][0]-self.lyric_lead-elapsed
                await asyncio.sleep(max(.15,min(1.5,seconds_until)))
            else:
                await asyncio.sleep(1.5)

    async def close(self):
        self.closed=True
        jobs=list(self.jobs)
        for job in jobs:job.cancel()
        await asyncio.gather(*jobs,return_exceptions=True)
        self.jobs.clear()
