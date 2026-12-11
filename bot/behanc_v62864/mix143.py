"""BEHANC 6.29.43: SoundCloud set support + bounded playlist + owned-pin lifecycle.

Extends the already installed Mix107/Mix115 without another playback client,
command handler, scheduler or Telegram session. Voice playback remains with Music.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import suppress
import inspect
import json
import os
from pathlib import Path
import sys
import logging
import math
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

LOG = logging.getLogger('behanc.mix143')
_SC_LIST_HOSTS = frozenset(('soundcloud.com', 'www.soundcloud.com', 'm.soundcloud.com',
                           'api.soundcloud.com', 'api-v2.soundcloud.com'))
_SC_TRACK_HOSTS = frozenset(('soundcloud.com', 'www.soundcloud.com', 'm.soundcloud.com'))
_SLUG = re.compile(r'^[a-zA-Z0-9_.-]{1,160}$')
_MAX_URL = 650


def soundcloud_playlist_url(value):
    """Allow only canonical HTTPS SoundCloud sets and API playlists.

    No arbitrary host redirects or free-form URLs are accepted as a playlist.
    Tracking params are discarded; private secret tokens are retained locally.
    """
    if not isinstance(value, str) or not 8 <= len(value.strip()) <= _MAX_URL:
        return None
    try:
        value = value.strip()
        p = urlsplit(value)
        host = (p.hostname or '').lower().rstrip('.')
        if p.scheme != 'https' or host not in _SC_LIST_HOSTS or p.username or p.password or p.port not in (None, 443) or p.fragment:
            return None
        parts = [x for x in p.path.split('/') if x]
        if host.startswith('api'):
            if len(parts) != 2 or parts[0] != 'playlists' or not parts[1].isdigit():
                return None
        else:
            if not (len(parts) in (3, 4) and parts[1].lower() == 'sets' and
                    _SLUG.fullmatch(parts[0]) and _SLUG.fullmatch(parts[2]) and
                    (len(parts) == 3 or re.fullmatch(r's-[A-Za-z0-9_-]{5,120}', parts[3]))):
                return None
        secret = parse_qs(p.query, keep_blank_values=False).get('secret_token', [])
        query = urlencode({'secret_token':secret[0]}) if len(secret) == 1 and re.fullmatch(r'[A-Za-z0-9_-]{3,180}',secret[0]) else ''
        return urlunsplit(('https',host,'/' + '/'.join(parts),query,''))
    except (TypeError, ValueError):
        return None


def soundcloud_track_url(value):
    if not isinstance(value, str) or len(value) > _MAX_URL:
        return None
    try:
        p=urlsplit(value)
        host=(p.hostname or '').lower().rstrip('.')
        pieces=[x for x in p.path.split('/') if x]
        if p.scheme != 'https' or host not in _SC_TRACK_HOSTS or p.username or p.password or p.port not in (None,443) or p.fragment:
            return None
        if not (len(pieces) in (2,3) and all(_SLUG.fullmatch(s) for s in pieces[:2]) and
                pieces[0].lower() not in ('discover','stations','playlists','search') and
                pieces[1].lower() not in ('sets','albums','likes','tracks','reposts','spotlight') and
                (len(pieces)==2 or pieces[2].startswith('s-'))):
            return None
        return urlunsplit(('https',host,'/'+ '/'.join(pieces), '', ''))
    except (TypeError, ValueError):
        return None


def _as_sc_track(info, requester, maximum):
    from ..music_media import Track
    if not isinstance(info,dict) or info.get('is_live') or info.get('live_status') in ('is_live','is_upcoming'):
        return None
    source = None
    for key in ('webpage_url','permalink_url','original_url','url'):
        source=soundcloud_track_url(info.get(key))
        if source:
            break
    if not source:
        return None
    title = str(info.get('track') or info.get('title') or '').strip()[:160]
    if not title or title.casefold() in ('[deleted]', '[private]', 'private track'):
        return None
    try:
        duration=float(info.get('duration') or 0)
    except (ValueError,TypeError,OverflowError):
        return None
    if not math.isfinite(duration) or duration < 0 or duration > maximum:
        return None
    artist=str(info.get('artist') or info.get('uploader') or info.get('channel') or 'Unknown artist').strip()[:110]
    artwork=str(info.get('thumbnail') or info.get('artwork_url') or '')[:600]
    return Track(title,artist,int(duration),source,artwork,'SoundCloud',requester)


async def soundcloud_inventory(self):
    """Lazy SoundCloud metadata reader. One subprocess per requested playlist.

    Metadata only, without audio download; finite count and runtime. The
    selected track is downloaded by the original Music engine just in time.
    """
    from ..network_safety import child_environment
    from . import mix107
    proc=None
    try:
        configured=int(os.environ.get('BEHANC_MIX_MAX_ENTRIES','300'))
    except (ValueError,TypeError):
        configured=300
    cap=max(13,min(configured,500))
    args=[sys.executable,'-m','bot.download_worker',
          '--ignore-config','--flat-playlist','--lazy-playlist','--skip-download',
          '--dump-json','--no-warnings','--socket-timeout','15',
          '--retries','2','--playlist-end',str(cap),'--',self.url]
    env=dict(child_environment(),PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    try:
        proc=await asyncio.create_subprocess_exec(*args,
             stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,
             env=env,start_new_session=True)
        self.proc=proc
        with suppress(OSError,PermissionError,ProcessLookupError):
            if hasattr(os,'setpriority'):
                os.setpriority(os.PRIO_PROCESS,proc.pid,10)
        begin=time.monotonic()
        timeouts=0
        while not self.closed and self.discovered<cap and time.monotonic()-begin<240:
            try:
                line=await asyncio.wait_for(proc.stdout.readline(),
                                            timeout=40 if not self.discovered else 23)
            except asyncio.TimeoutError:
                timeouts+=1
                if timeouts>=2:
                    LOG.warning('MIX143 SoundCloud metadata stalled after %s entries',self.discovered)
                    break
                continue
            if not line:break
            timeouts=0
            if len(line)>64000:continue
            try:meta=json.loads(line)
            except (ValueError,UnicodeError):continue
            track=_as_sc_track(meta,self.requester,self.ctl.obj.s.music.media.max_duration)
            if track is None or track.url in self.seen:continue
            self.seen.add(track.url)
            self.pending.append(track)
            self.discovered+=1
            self.event.set()
        if self.discovered==0:
            LOG.warning('MIX143 SoundCloud playlist empty or extraction unavailable')
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        LOG.warning('MIX143 SoundCloud inventory failed kind=%s',type(exc).__name__)
    finally:
        self.done=True
        self.event.set()
        await mix107._terminate(proc)
        if self.proc is proc:self.proc=None


def _is_busy(exc):
    message=str(exc).casefold()
    return any(x in message for x in ('queue is full','fila cheia','three tracks waiting',
           'too many tracks','queue busy','fila ocupada','rate limit','retryafter'))


async def robust_feed(self):
    """One pending track, no silent premature 12-second exit after a transition.

    Uses the original /play enqueue contract; no direct MTProto manipulation.
    """
    music=self.ctl.obj.s.music
    started=bool(music.current)
    first=True
    idle_since=None
    failures=defaultdict(int)
    refreshed=set()
    try:
        while not self.closed:
            if not self.pending:
                if self.done:
                    break
                self.event.clear()
                # No lost wake-up if inventory published between test and clear.
                if self.pending or self.done:
                    continue
                try:
                    await asyncio.wait_for(self.event.wait(),timeout=3)
                except asyncio.TimeoutError:
                    pass
                continue
            if len(music.queue) >= 1 or music.state in ('loading','paused') or music._request_skip:
                await asyncio.sleep(.45)
                continue
            if music.current and music.state == 'playing':
                started=True
            if not music.current and self.enqueued:
                idle_since=idle_since or time.monotonic()
                # No infinite feeder on a dead call. A natural track transition,
                # download, or rejoin is allowed far longer than 12 seconds.
                if started and time.monotonic()-idle_since > 90 and not music.queue:
                    LOG.warning('MIX143 feeder stopped reason=idle_transition_timeout')
                    break
            else:
                idle_since=None
            raw=self.pending[0]
            key=str(getattr(raw,'url',''))
            ready=await self._ready_track(raw)
            if ready is None:
                self.pending.popleft()
                self.skipped+=1
                LOG.info('MIX143 entry skipped reason=metadata_unavailable source=%s',
                         'soundcloud' if soundcloud_track_url(key) else 'other')
                continue
            try:
                await self.ctl.obj.music.enqueue(ready,self.chat)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures[key]+=1
                if _is_busy(exc) and failures[key] <= 10:
                    await asyncio.sleep(min(5,1+failures[key]*.5))
                    continue
                if key not in refreshed and not _is_busy(exc):
                    refreshed.add(key)
                    try:
                        fresh=await asyncio.wait_for(music.media.lookup(key,self.requester),timeout=25)
                        if (fresh is not None and getattr(fresh,'url',None)==key
                            and 1<=fresh.duration<=music.media.max_duration):
                            self.pending[0]=fresh
                            await asyncio.sleep(.2)
                            continue
                    except asyncio.CancelledError:
                        raise
                    except Exception as lookup_exc:
                        LOG.info('MIX143 metadata refresh unsuccessful kind=%s',type(lookup_exc).__name__)
                LOG.warning('MIX143 entry skipped reason=enqueue_refused kind=%s attempt=%s',
                            type(exc).__name__, failures[key])
                self.pending.popleft()
                self.skipped+=1
                failures.pop(key,None)
                continue
            self.pending.popleft()
            failures.pop(key,None)
            self.enqueued+=1
            if first:
                first=False
                await self.notify('Playlist ativa · próximas faixas em sequência.')
            pf=getattr(self.ctl.obj.music,'prefetch',None)
            if callable(getattr(pf,'schedule',None)):
                with suppress(Exception):pf.schedule()
            await asyncio.sleep(.2)
        if first and not self.closed:
            await self.notify('Playlist indisponível. Não há faixas reproduzíveis.')
        LOG.info('MIX143 completed source=%s discovered=%d queued=%d skipped=%d',
                 'soundcloud' if soundcloud_playlist_url(self.url) else 'youtube',
                 self.discovered,self.enqueued,self.skipped)
    except asyncio.CancelledError:
        raise
    finally:
        if self.ctl.sessions.get(self.chat) is self:
            self.ctl.sessions.pop(self.chat,None)
        if self.loader and not self.loader.done():
            self.loader.cancel()
            await asyncio.gather(self.loader,return_exceptions=True)


def _music_announcer(music):
    core=getattr(getattr(music,'s',None),'silent_core',None)
    return getattr(core,'playcard',None)


def _session_has_work(controller, chat_id):
    for session in tuple(getattr(controller,'sessions',{}).values()):
        if getattr(session,'chat',None)==chat_id and not getattr(session,'closed',False):
            if session.pending or not session.done:
                return True
    return False


async def release_owned_pin_when_idle(music,controller,delay):
    """Only unpin the message persisted by our own announcer, never all pins."""
    await asyncio.sleep(delay)
    if getattr(music,'current',None) or getattr(music,'queue',None):
        return False
    if getattr(music,'state',None) not in ('idle',None):
        return False
    chat=getattr(music,'chat_id',None)
    if not chat or _session_has_work(controller,chat):
        return False
    announcer=_music_announcer(music)
    if announcer is None:
        return False
    locks=getattr(announcer,'_telegraph_announce_locks',None)
    if not isinstance(locks,dict):
        locks={}
        announcer._telegraph_announce_locks=locks
    lock=locks.setdefault(chat,asyncio.Lock())
    async with lock:
        if music.current or music.queue or _session_has_work(controller,chat):
            return False
        mid=getattr(announcer,'_pinned',{}).get(str(chat))
        if not isinstance(mid,int) or mid<=0:
            return False
        try:
            await announcer.app.bot.unpin_chat_message(chat_id=chat,message_id=mid,
                                                        read_timeout=10,connect_timeout=6)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A network timeout can have an uncertain outcome. Never retry blind.
            LOG.warning('MIX143 owned-pin release unconfirmed kind=%s',type(exc).__name__)
            return False
        if announcer._pinned.get(str(chat))==mid:
            announcer._pinned.pop(str(chat),None)
            announcer._save_state()
        LOG.info('MIX143 owned-pin released after playback chat=%s message=%s',chat,mid)
        return True


def _install_music_hooks(obj):
    music=obj.r.s.music
    if getattr(music,'_mix143_lifecycle',False):
        return
    original_finish=getattr(music,'_finish',None)
    original_stop=getattr(music,'stop',None)
    if not (inspect.iscoroutinefunction(original_finish) and inspect.iscoroutinefunction(original_stop)):
        raise RuntimeError('MIX143 SAFE STOP: music lifecycle not async')

    def schedule(delay=20):
        old=getattr(music,'_mix143_release_task',None)
        if old and not old.done():old.cancel()
        try:
            loop=asyncio.get_running_loop()
            task=loop.create_task(release_owned_pin_when_idle(music,obj._mix107,delay),
                                  name='behanc143_pin_idle_reconcile')
            music._mix143_release_task=task
            # Retain a reference until the task completes; exceptions are logged.
            def finished(future):
                if future.cancelled():return
                try:future.result()
                except Exception as exc:LOG.warning('MIX143 pin lifecycle kind=%s',type(exc).__name__)
            task.add_done_callback(finished)
        except RuntimeError:
            pass

    async def finish_wrapper(*args,**kwargs):
        try:
            return await original_finish(*args,**kwargs)
        finally:
            schedule(22)

    async def stop_wrapper(*args,**kwargs):
        try:
            return await original_stop(*args,**kwargs)
        finally:
            schedule(7)

    music._finish=finish_wrapper
    music.stop=stop_wrapper
    music._mix143_lifecycle=True
    # One delayed reconciliation also clears a stale pin after a previous crash.
    schedule(65)


def install(obj):
    """Invoked once from Mix115.install after original hook registration."""
    if getattr(obj,'_mix143',False):
        return
    from . import mix107, mix115
    original_url=mix107.mix_url
    original_track=mix107.as_track
    original_inventory=mix107.MixSession.inventory
    if (getattr(original_url,'__module__',None)!=mix107.__name__ or
            getattr(original_track,'__module__',None)!=mix107.__name__ or
            getattr(mix107.MixSession.feed,'__module__',None)!=mix115.__name__ or
            getattr(original_inventory,'__module__',None)!=mix107.__name__):
        raise RuntimeError('MIX143 SAFE STOP: unknown playlist hook topology')

    def route(value):
        return soundcloud_playlist_url(value) or original_url(value)

    def to_track(rec,requester,maximum):
        return _as_sc_track(rec,requester,maximum) or original_track(rec,requester,maximum)

    async def inventory(self):
        if soundcloud_playlist_url(self.url):
            return await soundcloud_inventory(self)
        return await original_inventory(self)

    # Install everything only after validating the existing music contract.
    if not getattr(obj,'_mix107',None) or not getattr(obj.r.s,'music',None):
        raise RuntimeError('MIX143 SAFE STOP: missing Mix107/music instance')
    _install_music_hooks(obj)
    mix107.mix_url=route
    mix107.as_track=to_track
    mix107.MixSession.feed=robust_feed
    mix107.MixSession.inventory=inventory
    obj._mix143=True
    LOG.info('MIX143 enabled soundcloud_sets=1 bounded_playlist=1 pin_cleanup=1')
