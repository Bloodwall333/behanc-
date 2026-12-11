"""BEHANC 6.29.07: bounded YouTube mix inventory and one-next queue feeder.

No changes to audio, call transport, lyrics, sound quality, or existing prefetch.
The original /play is used for every non-playlist query.
"""
from __future__ import annotations
import asyncio
from collections import deque
from contextlib import suppress
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
from urllib.parse import parse_qs, quote, urlsplit

LOG = logging.getLogger('behanc.mix107')
VID = re.compile(r'^[A-Za-z0-9_-]{11}$')
LIST = re.compile(r'^[A-Za-z0-9_-]{8,180}$')
MAX_LIST = 300  # Finite guard for YouTube's auto-generated / effectively infinite mixes.
HOSTS = frozenset(('youtube.com', 'www.youtube.com', 'music.youtube.com', 'm.youtube.com', 'youtu.be'))


def mix_url(value: str):
    """Canonical HTTPS only, with a real YouTube list ID (no generic URL handler)."""
    if not isinstance(value, str) or len(value) > 500:
        return None
    try:
        p = urlsplit(value.strip())
        if (p.scheme != 'https' or (p.hostname or '').lower() not in HOSTS
            or p.username or p.password or p.port not in (None, 443)
            or p.fragment):
            return None
        vals = parse_qs(p.query)
        lid = (vals.get('list') or [''])[0]
        if not LIST.fullmatch(lid):
            return None
        host = (p.hostname or '').lower()
        if host == 'youtu.be':
            video = p.path.strip('/')
        elif p.path == '/watch':
            video = (vals.get('v') or [''])[0]
        elif p.path == '/playlist':
            video = ''
        else:
            return None
        if video:
            if not VID.fullmatch(video):
                return None
            # Keep watch + list for YouTube Mix / RD-radio which can differ
            # from the plain /playlist?list=RD... expansion.
            return f'https://www.youtube.com/watch?v={video}&list={quote(lid)}'
        if lid.startswith("RD") and VID.fullmatch(lid[2:]):  # BEHANC_PROFILE_REPAIR_62922_MIX
            return f"https://www.youtube.com/watch?v={lid[2:]}&list={quote(lid)}&start_radio=1"
        return 'https://www.youtube.com/playlist?list=' + quote(lid)
    except (ValueError, TypeError):
        return None


def as_track(rec: dict, requester: int, maximum: int):
    """Only true YouTube video entries, no live/privately-blocked pseudo records."""
    from ..music_media import Track
    if not isinstance(rec, dict) or rec.get('is_live') or rec.get('live_status') in ('is_live', 'is_upcoming'):
        return None
    vid = str(rec.get('id') or '')
    if not VID.fullmatch(vid):
        value = str(rec.get('url') or '')
        try:
            parsed = urlsplit(value)
            if (parsed.scheme == 'https' and parsed.hostname in HOSTS):
                vid = (parse_qs(parsed.query).get('v') or [''])[0]
        except ValueError:
            return None
    if not VID.fullmatch(vid):
        return None
    title = str(rec.get('title') or rec.get('track') or '').strip()[:160]
    if not title or title.casefold() in ('[deleted video]', '[private video]', 'private video', 'deleted video'):
        return None
    try:
        duration = float(rec.get('duration') or 0)
        if not math.isfinite(duration) or duration < 0 or duration > maximum:
            return None
    except (ValueError, TypeError, OverflowError):
        return None
    artist = str(rec.get('artist') or rec.get('uploader') or rec.get('channel') or 'Unknown artist')[:110]
    url = 'https://www.youtube.com/watch?v=' + vid
    thumb = 'https://i.ytimg.com/vi/' + vid + '/hqdefault.jpg'
    return Track(title, artist, int(duration), url, thumb, 'YouTube', requester)


async def _terminate(proc):
    if proc is None or proc.returncode is not None:
        return
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), 2)
    except asyncio.TimeoutError:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), 2)


class MixSession:
    def __init__(self, controller, chat: int, requester: int, url: str, notice):
        self.ctl = controller
        self.chat = chat
        self.requester = requester
        self.url = url
        self.notice = notice
        self.pending = deque()          # Flat metadata only; never downloaded bytes.
        self.seen = set()
        self.discovered = 0
        self.enqueued = 0
        self.skipped = 0
        self.done = False
        self.closed = False
        self.proc = None
        self.started = time.monotonic()
        self.last_play = 0.0
        self.event = asyncio.Event()
        self.loader = None
        self.feeder = None

    async def notify(self, message):
        if self.notice is None:
            return
        try:
            await self.notice.edit_text(message, reply_markup=None)
        except Exception as exc:
            LOG.debug('mix notice update: %s', type(exc).__name__)

    async def start(self):
        self.loader = asyncio.create_task(self.inventory(), name='behanc107_mix_inventory')
        self.feeder = asyncio.create_task(self.feed(), name='behanc107_mix_feed')

    async def close(self):
        self.closed = True
        self.event.set()
        for t in (self.loader, self.feeder):
            if t and not t.done() and t is not asyncio.current_task():
                t.cancel()
        await _terminate(self.proc)
        await asyncio.gather(*(x for x in (self.loader, self.feeder) if x and x is not asyncio.current_task()), return_exceptions=True)
        self.pending.clear()

    async def inventory(self):
        """yt-dlp flat metadata stream: no audio, thumbnails, MP3 or full playlist JSON."""
        from ..network_safety import child_environment
        proc = None
        # Respect a private configured ceiling but never truncate at twelve.
        try:
            configured = int(os.getenv('BEHANC_MIX_MAX_ENTRIES', '300'))
        except (TypeError, ValueError):
            configured = 300
        cap = max(13, min(configured, 1000))
        args = [sys.executable, '-m', 'bot.download_worker',
                '--ignore-config', '--yes-playlist', '--flat-playlist', '--lazy-playlist', '--skip-download',
                '--dump-json', '--no-warnings', '--socket-timeout', '10',
                '--retries', '1', '--playlist-end', str(cap), '--', self.url]
        env = dict(child_environment(), PYTHONPATH=str(Path(__file__).resolve().parents[2]))
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, env=env,
                start_new_session=True)
            self.proc = proc
            # Metadata extraction is lower priority than active FFmpeg/voice.
            try:
                if hasattr(os, 'setpriority'):
                    os.setpriority(os.PRIO_PROCESS, proc.pid, 10)
            except (PermissionError, ProcessLookupError, OSError):
                pass
            start = time.monotonic()
            while not self.closed and self.discovered < cap and time.monotonic() - start < 180:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=22 if self.discovered == 0 else 15)
                except asyncio.TimeoutError:
                    LOG.warning('MIX107 metadata timeout after %s entries', self.discovered)
                    break
                if not line:
                    break
                if len(line) > 64_000:
                    continue
                try:
                    info = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                # Entry-level validation done before it enters our bounded inventory.
                t = as_track(info, self.requester, self.ctl.obj.s.music.media.max_duration)
                if not t or t.url in self.seen:
                    continue
                self.seen.add(t.url)
                self.pending.append(t)
                self.discovered += 1
                self.event.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('MIX107 metadata failed: %s', type(exc).__name__)
        finally:
            self.done = True
            self.event.set()
            await _terminate(proc)
            if self.proc is proc:
                self.proc = None

    async def _ready_track(self, track):
        if track.duration > 0:
            return track
        # Flat lists may omit duration. Resolve only the ONE track about to
        # enter the queue; never resolve the entire 300-track inventory.
        try:
            return await asyncio.wait_for(self.ctl.obj.s.music.media.lookup(track.url, self.requester), timeout=24)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.info('MIX107 track skipped: metadata unavailable')
            return None

    async def feed(self):
        m = self.ctl.obj.s.music
        was_active = bool(m.current)
        initial = True
        idle_since = None
        try:
            while not self.closed:
                if not self.pending:
                    if self.done:
                        break
                    self.event.clear()
                    try:
                        await asyncio.wait_for(self.event.wait(), 3)
                    except asyncio.TimeoutError:
                        pass
                    continue
                # Do not load the entire mix into music.queue. Keep one pending
                # track only; legacy queue limits remain safely untouched.
                if len(m.queue) >= 1 or m.state in ('loading','paused') or m._request_skip:
                    await asyncio.sleep(.65)
                    continue
                if not m.current and self.enqueued:
                    # During natural transition current may be momentarily None.
                    # Do not confuse this with a deliberate /music stop.
                    if idle_since is None:
                        idle_since = time.monotonic()
                    if was_active and time.monotonic() - idle_since > 12:
                        LOG.info('MIX107 stops: voice queue inactive')
                        break
                else:
                    idle_since = None
                if m.current and m.state == 'playing':
                    was_active = True
                track = self.pending[0]
                ready = await self._ready_track(track)
                if ready is None:
                    self.pending.popleft();self.skipped += 1
                    continue
                try:
                    # Uses the existing SELECTED-track validation and enqueue.
                    # No second metadata request if the flat entry has duration.
                    await self.ctl.obj.music.enqueue(ready, self.chat)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Queue may be locked/busy; wait for a slot, do not spawn
                    # duplicate jobs or post a new message every retry.
                    LOG.info('MIX107 queue waiting: %s', type(exc).__name__)
                    await asyncio.sleep(2)
                    continue
                self.pending.popleft()
                self.enqueued += 1
                if initial:
                    initial = False
                    await self.notify('Mix ativo · próxima faixa preparada automaticamente.\nA fila continuará além de 12 músicas, conforme disponibilidade no YouTube.')
                # Existing prefetch module v6.29.06 prepares only queue[0].
                pf = getattr(self.ctl.obj.music, 'prefetch', None)
                if pf is not None and callable(getattr(pf, 'schedule', None)):
                    pf.schedule()
                await asyncio.sleep(.45)
            if initial and not self.closed:
                await self.notify('Mix indisponível. Não foi possível obter faixas reproduzíveis.')
            LOG.info('MIX107 end: found=%d queued=%d skipped=%d',self.discovered,self.enqueued,self.skipped)
        except asyncio.CancelledError:
            raise
        finally:
            if self.ctl.sessions.get(self.chat) is self:
                self.ctl.sessions.pop(self.chat, None)
            # Do not clear the music queue, and don't cancel the in-flight
            # downloader for the current song. Closing only metadata reader.
            if self.loader and not self.loader.done():
                self.loader.cancel()
                await asyncio.gather(self.loader, return_exceptions=True)


class Controller:
    def __init__(self, obj):
        self.obj = obj
        self.sessions = {}
        self.previous = obj.play
        self.previous_close = obj.close
        self.previous_stop = obj.r.s.music.stop
        async def on_stop(*args, **kwargs):
            for session in list(self.sessions.values()):
                await session.close()
            self.sessions.clear()
            return await self.previous_stop(*args, **kwargs)
        obj.r.s.music.stop = on_stop

    async def play(self, update, context):
        args = list(getattr(context, 'args', None) or ())
        url = mix_url(' '.join(args).strip()) if len(args) == 1 else None
        if not url:
            return await self.previous(update, context)
        from telegram.ext import ApplicationHandlerStop
        chat = self.obj.group(update, voice=True)
        user = update.effective_user
        if chat.id in self.sessions:
            await update.effective_message.reply_text('Já existe um mix em execução neste grupo.', do_quote=False)
            raise ApplicationHandlerStop
        if not self.obj.r.rate(('mix107', chat.id, user.id), 1, 8):
            raise ApplicationHandlerStop
        notice = await update.effective_message.reply_text('Mix · preparando a primeira faixa.', do_quote=False)
        item = MixSession(self, chat.id, user.id, url, notice)
        self.sessions[chat.id] = item
        try:
            await item.start()
        except Exception:
            self.sessions.pop(chat.id, None)
            await item.close()
            raise
        raise ApplicationHandlerStop

    async def close(self):
        for item in list(self.sessions.values()):
            await item.close()
        self.sessions.clear()
        return await self.previous_close()


def install(obj):
    """Called before runtime handler registration. Non-mix requests untouched."""
    if getattr(obj, '_mix107', None):
        return obj._mix107
    from telegram.ext import CommandHandler
    inst = Controller(obj)
    obj._mix107 = inst
    # Existing CommandHandler('play', obj.play) keeps its original callback;
    # install a preceding mix-only handler, leaving all non-mix /play requests
    # to the current implementation without duplicate dispatch.
    async def mix_command(update, context):
        args = list(getattr(context, 'args', None) or ())
        if len(args) == 1 and mix_url(args[0]):
            return await inst.play(update, context)
        return None
    h = CommandHandler('play', mix_command)
    obj.r.app.add_handler(h, group=-999_951)
    obj.r.wrap_handler(h)
    obj.close = inst.close
    LOG.info('MIX107 ready: flat lazy inventory / max entries via BEHANC_MIX_MAX_ENTRIES')
    return inst
