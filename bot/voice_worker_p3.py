"""Private child process: the only module that loads PyTgCalls and NTgCalls."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import faulthandler
import fcntl
import hashlib
from importlib.metadata import version
import json
import logging
import os
from pathlib import Path
import platform
import resource
import signal
import sys
import time
import threading

from .call_media import ffmpeg_commands, local_media, probe_media, video_dimensions, verify_video_frames
from .voice import VoiceSettings, flood_seconds
from .voice_process import READ_ONLY

PROTOCOL = sys.stdout
MAX_REQUEST = 16384
_EMIT_LOCK = threading.Lock()



def _tgcrypto_active():
    """MTProto AES in C instead of pure Python: the biggest single speedup."""
    try:
        import tgcrypto  # noqa: F401
        return True
    except Exception:
        return False

def emit(**event):
    """Serialize child protocol writes from async work and health threads."""
    wire = json.dumps(event, ensure_ascii=True, separators=(',', ':')) + '\n'
    with _EMIT_LOCK:
        PROTOCOL.write(wire)
        PROTOCOL.flush()


def error_event(exc):
    name = type(exc).__name__
    permanent = name in {'AuthKeyUnregistered', 'AuthKeyDuplicated', 'SessionRevoked',
        'SessionExpired', 'UserDeactivated', 'UserDeactivatedBan', 'ApiIdInvalid',
        'DependencyMismatch', 'SessionAuthenticationRequired'}
    return dict(error_type=name, retry_after=60 if name == 'SessionLeaseBusy' else flood_seconds(exc) or 0,
                permanent=permanent)


class DependencyMismatch(RuntimeError):
    pass


class SessionLeaseBusy(RuntimeError):
    pass


class SessionAuthenticationRequired(RuntimeError):
    pass


async def _startup_stage(name, operation, timeout):
    """Bound an MTProto stage and identify the operation, without logging secrets."""
    started = time.monotonic()
    logging.info('VOICE STARTUP | %s | begin', name)
    emit(event='stage', name=name)
    try:
        result = await asyncio.wait_for(operation, timeout=timeout)
    except asyncio.TimeoutError:
        logging.error('VOICE STARTUP | %s | timeout after %ss', name, timeout)
        raise RuntimeError(f'Voice initialization stalled at {name} ({timeout}s)') from None
    logging.info('VOICE STARTUP | %s | done in %.2fs', name, time.monotonic()-started)
    return result


async def open_authenticated_session(client):
    """Authenticate an existing user session, with bounded, observable stages."""
    authorized = await _startup_stage('mtproto.connect', client.connect(), 90)
    if not authorized:
        await _startup_stage('mtproto.disconnect', client.disconnect(), 10)
        raise SessionAuthenticationRequired('Regenerate the session outside the running bot.')
    try:
        client.me = await _startup_stage('mtproto.get_me', client.get_me(), 20)
        if getattr(client.me, 'is_bot', False):
            raise SessionAuthenticationRequired('Group calls require an MTProto user account.')
        await _startup_stage('mtproto.initialize', client.initialize(), 20)
    except BaseException:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=10)
        except Exception:
            pass
        raise


@contextmanager
def session_lease(settings, directory=None, wait=0):
    """One process per session. After a bot restart the previous worker may need a
    few seconds to leave the call; `wait` seconds are granted before giving up."""
    directory = Path(directory or Path.home() / '.cache' / 'media_guard_sessions')
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    identity = hashlib.sha256((str(settings.api_id) + ':' + settings.session_string).encode()).hexdigest()
    fd = os.open(directory / f'{identity}.lock', os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SessionLeaseBusy('Another process already owns this MTProto session.') from None
                time.sleep(.5)
        yield
    finally:
        os.close(fd)


class ResourceMeter:
    def __init__(self):
        self.previous = None
        self.ticks = os.sysconf('SC_CLK_TCK')
        self.page = os.sysconf('SC_PAGE_SIZE')
        self.cpus = len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else os.cpu_count() or 1

    def sample(self):
        try:
            # Some container/PRoot procfs mounts expose host PIDs. Use procfs's
            # own self ID for its counters, never assume it equals os.getpid().
            proc_id = int(Path('/proc/self/stat').read_text().split(' ', 1)[0])
        except (OSError, ValueError):
            return {'cpu_percent_one_core': None, 'rss_mb': None, 'available_cpus': self.cpus}
        pending, seen = [proc_id], set()
        counters, rss, threads = {}, 0, 0
        ffmpeg_total, ffmpeg_video, ffmpeg_audio = 0, False, False
        # Read-only procfs IO counters: evidence of raw frames written to the
        # native consumer, without intercepting data or altering the image.
        video_bytes, audio_bytes = 0, 0
        video_io_readable, audio_io_readable = False, False
        inspected = False
        while pending and len(seen) < 64:
            pid = pending.pop()
            if pid in seen:
                continue
            seen.add(pid)
            try:
                fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
                counters[(pid, fields[19])] = (int(fields[11]) + int(fields[12])) / self.ticks
                rss += max(0, int(fields[21])) * self.page
                threads += int(fields[17])
                pending.extend(int(p) for p in Path(f'/proc/{pid}/task/{pid}/children').read_text().split())
                # Observe the real native decoder processes without probing a
                # remote stream or introducing load into the video pipeline.
                if Path(f'/proc/{pid}/comm').read_text().strip() == 'ffmpeg':
                    inspected = True
                    ffmpeg_total += 1
                    command = Path(f'/proc/{pid}/cmdline').read_bytes()[:8192].replace(b'\0', b' ').decode('utf-8', 'replace')
                    is_video = '-map 0:v:0' in command and '-f rawvideo' in command
                    is_audio = '-f s16le' in command and ('-map 0:a:0' in command or '-map 1:a:0' in command)
                    ffmpeg_video |= is_video
                    ffmpeg_audio |= is_audio
                    if is_video or is_audio:
                        try:
                            # wchar is cumulative bytes emitted via write(2).
                            # Includes log writes, hence it is a conservative
                            # liveness signal, not a real frame-rate meter.
                            data = Path(f'/proc/{pid}/io').read_text()
                            total = next(int(line.partition(':')[2].strip())
                                         for line in data.splitlines() if line.startswith('wchar:'))
                            if is_video:
                                video_bytes += total
                                video_io_readable = True
                            if is_audio:
                                audio_bytes += total
                                audio_io_readable = True
                        except (OSError, ValueError, StopIteration):
                            pass
            except (OSError, ValueError, IndexError):
                pass
        now = time.monotonic()
        percent = None
        if self.previous:
            old_time, old_counters = self.previous
            used = sum(max(0, value-old_counters.get(pid, 0)) for pid, value in counters.items())
            percent = round(used / max(.1, now - old_time) * 100, 1)
        self.previous = now, counters
        return {'telemetry_sample_time': now, 'cpu_percent_one_core': percent,
                'cpu_percent_capacity': round(percent/self.cpus, 1) if percent is not None else None,
                'rss_mb': round(rss / 1024**2, 1), 'threads': threads,
                'processes': len(seen), 'available_cpus': self.cpus,
                'ffmpeg_processes': ffmpeg_total,
                'ffmpeg_video_observed': ffmpeg_video,
                'ffmpeg_audio_observed': ffmpeg_audio,
                'video_probe_supported': inspected or ffmpeg_audio or ffmpeg_video,
                'ffmpeg_video_output_bytes': video_bytes if video_io_readable else None,
                'ffmpeg_audio_output_bytes': audio_bytes if audio_io_readable else None}


class IndependentHealth:
    """Avoid false heartbeat timeouts when native MTProto blocks asyncio.

    Pulse emission does not depend on the main event loop or on expensive
    /proc sampling. Telemetry uses a second daemon thread and cached results.
    Each thread stops with its worker process; it never restarts a call.
    """
    def __init__(self, engine, meter):
        self.engine = engine
        self.meter = meter
        self.done = threading.Event()
        self.resources = {}
        self.loop_seen = time.monotonic()
        self.pulse = threading.Thread(target=self._pulse, name='mg-voice-heartbeat', daemon=True)
        self.sampler = threading.Thread(target=self._sample, name='mg-voice-meter', daemon=True)

    def start(self):
        self.pulse.start()
        self.sampler.start()

    def _pulse(self):
        while not self.done.is_set():
            try:
                # Copy cached information, never wait for the metrics scanner.
                emit(event='heartbeat', connected=bool(self.engine.connected),
                     resources=dict(self.resources, stream=self.engine.profile,
                                    event_loop_lag_seconds=round(time.monotonic()-self.loop_seen, 1)))
            except (BrokenPipeError, OSError):
                return
            except Exception:
                logging.exception('Voice health pulse failed')
            self.done.wait(3)

    def _sample(self):
        while not self.done.is_set():
            try:
                self.resources = self.meter.sample()
            except Exception:
                logging.warning('Voice telemetry read failed')
            self.done.wait(12)

    def close(self):
        self.done.set()
        # Never block voice shutdown on PRoot /proc reads.
        self.pulse.join(timeout=.5)
        self.sampler.join(timeout=.5)


class NativeEngine:
    def __init__(self, settings, root, threads, fps, video_device=None, video_preflight=None):
        self.cfg, self.root, self.threads, self.fps = settings, Path(root), threads, fps
        self.video_device = (video_device if video_device is not None else
                             os.getenv('SCREEN_VIDEO_DEVICE', 'screen')).strip().lower()
        self.video_preflight = (video_preflight if video_preflight is not None else
                                os.getenv('SCREEN_VIDEO_PREFLIGHT', '1').strip() != '0')
        self.client = self.calls = None
        self.connected = False
        self.flood_until = 0
        self.profile = {}
        self._stream_start_time = 0.0
        self._validated_preflight = {}  # (path, size, mtime_ns, dimensions)
        self._mg56_pcm_cache = {}
        # MG73: only stage labels are exported, never file paths or media URLs.
        self._mg73_stage = 'idle'
        self._mg73_pcm_bridge = False
        self._mg73_audio_preflight = {}

    async def start(self):
        versions = {name: version(name) for name in ('py-tgcalls', 'ntgcalls', 'pyrogrammod')}
        if versions['py-tgcalls'] != '3.0.0' or versions['ntgcalls'] != '3.0.7':
            raise DependencyMismatch('Use the pinned voice requirements.')
        import_started = time.monotonic()
        emit(event='stage', name='pyrogram.import')
        logging.info('VOICE STARTUP | pyrogram.import | begin')
        from pyrogram import Client
        from pyrogram.session import Session
        # The library drops the connection and starts over when the handshake
        # takes 2 s, which on a slow link means it may never finish.
        Session.START_TIMEOUT = max(15, Session.START_TIMEOUT)
        logging.info('VOICE STARTUP | pyrogram.import | done in %.2fs', time.monotonic()-import_started)
        emit(event='stage', name='pytgcalls.import')
        from pytgcalls import PyTgCalls
        from pytgcalls.pytgcalls_session import PyTgCallsSession
        from pytgcalls.types import ChatUpdate, GroupCallParticipant, StreamEnded, UpdatedGroupCallParticipant
        PyTgCallsSession.notice_displayed = True  # skips two GitHub version checks during the start
        self.client = Client('media_guard_voice', api_id=self.cfg.api_id, api_hash=self.cfg.api_hash,
                             session_string=self.cfg.session_string, in_memory=True)
        # MG41_RUNTIME_SHIP: drain updates before storage.close.
        from .client_lifecycle_v62841 import attach as attach_lifecycle41
        attach_lifecycle41(self.client)
        await open_authenticated_session(self.client)
        # MG_VOICE_PEER_WARM_62711
        from .voice_peer_warm_v62711 import warm_voice_target
        await warm_voice_target(self.client, self.cfg.chat_id,
                                cache=Path(self.root) / 'voice_runtime' / 'peer.json')
        self.calls = PyTgCalls(self.client)

        async def update(client, event):
            if event.chat_id != self.cfg.chat_id:
                return
            if isinstance(event, StreamEnded):
                # A delayed StreamEnded from the *previous* source may arrive
                # after a seek/replacement. Do not terminate the new item.
                # Short items still end through the measured duration timer.
                if time.monotonic() - self._stream_start_time >= 4.0:
                    # MG_SCREEN_CONTINUITY_62731: PyTgCalls reports audio and video
                    # independently. Do not interpret the audio EOF as video EOF.
                    stream_kind = ('video' if event.stream_type == StreamEnded.Type.VIDEO
                                   else 'audio' if event.stream_type == StreamEnded.Type.AUDIO
                                   else 'unknown')
                    emit(event='stream_end', stream_type=stream_kind)
            elif isinstance(event, ChatUpdate) and event.status & ChatUpdate.Status.LEFT_CALL:
                self.connected = False
                emit(event='disconnected')
            elif (isinstance(event, UpdatedGroupCallParticipant)
                    and event.participant.user_id == getattr(self.client.me, 'id', None)
                    and event.action in (GroupCallParticipant.Action.KICKED, GroupCallParticipant.Action.LEFT)):
                await self._call_lost('left')  # Telegram dropped this account from the call
        self.calls.on_update()(update)
        self._watch_connection()
        # MG29_MUSIC_GROUP_FAST_62829: passive MTProto call-participant events; no call-stack modifications.
        from .music_group_yesorno_v62829 import install_worker as _install_group_raw29
        _install_group_raw29(self.client,self.cfg,emit)
        await _startup_stage('pytgcalls.start', self.calls.start(), 25)
        versions.update(tgcrypto=_tgcrypto_active(), python=platform.python_version(), machine=platform.machine(),
                        gil_enabled=getattr(sys, '_is_gil_enabled', lambda: True)())
        return versions

    def _watch_connection(self):
        """PyTgCalls only clears its caches when the audio connection of a running
        call dies, without any event: the bot kept 'playing' into the void."""
        original = self.calls._handle_connection_changed

        async def changed(chat_id, info):
            joining = chat_id in self.calls._wait_connect  # the library retries a join itself
            await original(chat_id, info)
            state = getattr(getattr(info, 'state', None), 'name', '')
            if chat_id == self.cfg.chat_id and not joining and state in ('TIMEOUT', 'FAILED', 'CLOSED'):
                await self._call_lost(state.lower())
        self.calls._handle_connection_changed = changed

    async def _call_lost(self, reason):
        cid = self.cfg.chat_id
        if not self.connected or cid in self.calls._wait_connect:
            return
        if cid in await self.calls._binding.calls():
            if reason in ('closed', 'left'):
                return  # an older connection of a call that is already running again
            await self._drop_native_call()
        # Otherwise the rejoin is mistaken for a kick: same account, new source.
        cache = getattr(getattr(getattr(self.calls, '_app', None), '_bind_client', None), '_cache', None)
        cache = getattr(cache, '_call_participants_cache', None)
        if cache is not None:
            cache.pop(cid)
        self.connected, self.profile = False, {}
        logging.warning('VOICE CONNECTION | lost=%s', reason)
        emit(event='disconnected', reason='connection_' + reason)

    async def _drop_native_call(self):
        try:
            await self.calls._binding.stop(self.cfg.chat_id)
        except Exception:
            pass  # already gone

    async def _play(self, stream):
        """calls.play() joins when needed. An unanswered join must end here: the
        supervisor would otherwise kill this process, and starting it is slow."""
        try:
            await asyncio.wait_for(self.calls.play(self.cfg.chat_id, stream), 100)
        except asyncio.TimeoutError:
            await self._drop_native_call()
            self.connected, self.profile = False, {}
            emit(event='disconnected', reason='join_timeout')
            raise

    async def _call_members(self):
        """Who is in the group call, asked from Telegram itself (up to 1000 people).
        Works without this account being in the call. Raises on network trouble."""
        from pyrogram.raw.functions.channels import GetFullChannel
        from pyrogram.raw.functions.messages import GetFullChat
        from pyrogram.raw.functions.phone import GetGroupCall, GetGroupParticipants
        cid = self.cfg.chat_id
        cached=getattr(self,'_mg20_call_cache',None)
        if cached and cached[0]>time.monotonic():
            ref=cached[1]
        else:
            peer = await self.client.resolve_peer(cid)
            if hasattr(peer,'channel_id'):
                from pyrogram.raw.types import InputChannel
                channel = InputChannel(channel_id=peer.channel_id,access_hash=peer.access_hash)
                full = await asyncio.wait_for(self.client.invoke(GetFullChannel(channel=channel)),timeout=5)
            else:
                full = await asyncio.wait_for(self.client.invoke(GetFullChat(chat_id=abs(cid))),timeout=5)
            call = getattr(full.full_chat,'call',None)
            if not call:
                return {'known':False,'complete':False,'reason':'no_call'}
            from pyrogram.raw.types import InputGroupCall
            ref=InputGroupCall(id=call.id, access_hash=call.access_hash)
            self._mg20_call_cache=(time.monotonic()+45,ref)
        data = await asyncio.wait_for(self.client.invoke(GetGroupCall(call=ref,limit=200)),timeout=6)
        users, people = set(), {}
        def collect(batch):
            for user in getattr(batch,'users',None) or ():
                people[getattr(user,'id',None)] = user
            for item in batch.participants:
                if getattr(item,'left',False):continue
                uid = getattr(getattr(item,'peer',None),'user_id',None)
                if isinstance(uid,int) and uid>0:users.add(uid)
        collect(data)
        offset = getattr(data,'participants_next_offset','') or ''
        pages = 0
        while offset and pages < 4:
            batch = await asyncio.wait_for(self.client.invoke(GetGroupParticipants(
                call=ref, ids=[], sources=[], offset=offset, limit=200)),timeout=6)
            collect(batch)
            offset = getattr(batch,'next_offset','') or ''
            pages+=1
        return {'known':not bool(offset),'complete':not bool(offset),'users':users,'people':people}

    async def _mg55_participants(self):
        """(records, reason) for the call-time ranking; records is None when unknown."""
        if self.client is None or not getattr(self.client, 'is_connected', False):
            return None, 'offline'
        if time.monotonic() < getattr(self, '_members_flood_until', 0):
            return None, 'flood_wait'
        try:
            found = await self._call_members()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._mg20_call_cache = None
            wait = getattr(exc, 'value', None)
            if type(exc).__name__.startswith('FloodWait') and isinstance(wait, (int, float)):
                self._members_flood_until = time.monotonic() + wait + 5   # asking again only prolongs it
            return None, type(exc).__name__[:50]
        if found.get('reason') == 'no_call':
            return [], 'no_call'
        me = getattr(getattr(self.client, 'me', None), 'id', None)
        records = []
        for uid in sorted(found['users'] - {me})[:200]:
            person = found['people'].get(uid)
            if getattr(person, 'bot', False):
                continue
            name = f"{getattr(person, 'first_name', '') or ''} {getattr(person, 'last_name', '') or ''}".strip()
            records.append({'user_id': uid, 'name': name[:40], 'username': str(getattr(person, 'username', '') or '')[:32]})
        # One event is one line of at most 64 KB; without names it always fits.
        if len(json.dumps(records)) > 48_000:
            records = [{'user_id': r['user_id'], 'name': '', 'username': ''} for r in records]
        return records, 'ok'

    def _schedule_video_reannounce(self, cid):
        """iPhone clients that were already in the call often do not render a
        video track that starts after they joined, until they leave and come
        back. A brief pause/resume a few seconds in makes Telegram send a
        fresh participant update, and the clients subscribe to the video.
        BEHANC_SCREEN_REANNOUNCE=0 turns it off."""
        if os.environ.get('BEHANC_SCREEN_REANNOUNCE', '1').strip().lower() in ('0', 'off', 'false', 'no'):
            return
        generation = self._stream_start_time
        old = getattr(self, '_reannounce_task', None)
        if old is not None and not old.done():
            old.cancel()

        async def nudge():
            paused = False
            try:
                await asyncio.sleep(float(os.environ.get('BEHANC_SCREEN_REANNOUNCE_DELAY', '4')))
                if self._stream_start_time != generation or not self.connected:
                    return  # another item started meanwhile: leave it alone
                await asyncio.wait_for(self.calls.pause(cid), 3)
                paused = True
                await asyncio.sleep(0.3)
                await asyncio.wait_for(self.calls.resume(cid), 3)
                paused = False
                logging.info('SCREEN REANNOUNCE | video track re-signalled for late or iOS viewers')
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logging.info('SCREEN REANNOUNCE | skipped=%s', type(exc).__name__[:48])
            finally:
                if paused:  # never leave the stream paused, whatever happened
                    try:
                        await asyncio.wait_for(self.calls.resume(cid), 3)
                    except Exception:
                        pass

        self._reannounce_task = asyncio.create_task(nudge(), name='screen_reannounce')

    async def execute(self, request):
        if request.get('chat_id') != self.cfg.chat_id:
            raise ValueError('Call commands are restricted to the configured group.')
        op = request.get('op')
        if isinstance(op, str) and op.startswith('be51_'):  # BEHANC_SENTINEL_62851
            from .sentinel_v62851.worker import dispatch as sentinel_dispatch
            return await sentinel_dispatch(self, request)
        cid = self.cfg.chat_id
        if op in ('join', 'silence'):
            if op == 'silence' and not self.connected:
                return self.profile
            # JOIN is idempotent. Replaying the silence source on each join
            # replaces an active song or screen and causes native session races.
            if not self.connected or op == 'silence':
                from pytgcalls.types import ExternalMedia, MediaStream
                from pytgcalls.types.raw import AudioParameters
                await self._play(MediaStream(ExternalMedia.AUDIO, AudioParameters(bitrate=48000, channels=2)))
                self.connected, self.profile = True, {}
        elif op in ('play_audio', 'play_video'):
            self._mg73_stage = 'resolve_media'
            self._mg73_pcm_bridge = False
            _mg73_begin = time.monotonic()
            requested = request.get('path')
            if isinstance(requested, str) and requested.startswith('http://'):
                from .progressive import local_progressive
                path, probe_path = local_progressive(requested, self.root)
            else:
                path = local_media(requested, self.root)
                probe_path = path
            self._mg73_stage = 'probe_media'
            probe = await probe_media(probe_path)
            has_audio = any(s.get('codec_type') == 'audio' for s in probe.get('streams', []))
            if op == 'play_audio' and not has_audio:
                raise ValueError('The local media has no audio stream.')
            dimensions = None
            device = self.video_device if op == 'play_video' else None
            if device is not None and device not in ('screen', 'camera'):
                raise ValueError('SCREEN_VIDEO_DEVICE must be screen or camera.')
            if op == 'play_video':
                self._mg73_stage = 'video_contract'
                dimensions = video_dimensions(probe, request.get('profile', 'quality'), self.fps)
                if self.video_preflight:
                    # A verified, unchanged local file need not be decoded again
                    # on seek or track regeneration. Never cache growing live
                    # progressive spools, whose data may still be incomplete.
                    is_live_spool = isinstance(path, str) and path.startswith('http://127.0.0.1:')
                    identity = None
                    if not is_live_spool:
                        stamp = probe_path.stat()
                        identity = (str(probe_path), stamp.st_size, stamp.st_mtime_ns,
                                    tuple(dimensions))
                    if identity is None or self._validated_preflight.get(str(probe_path)) != identity:
                        self._mg73_stage = 'video_preflight'
                        await verify_video_frames(probe_path, dimensions,
                                                  start_seconds=request.get('start_seconds', 0))
                        if identity is not None:
                            if len(self._validated_preflight) >= 12:
                                self._validated_preflight.clear()
                            self._validated_preflight[str(probe_path)] = identity
                    else:
                        logging.info('Video preflight reused for unchanged local media')
            # Audio was probed once above; extra ffmpeg decodes only delayed the start.
            # Stable profile changes video dimensions, never audio fidelity.
            audio_rate = 48000
            offset = request.get('start_seconds', 0)
            if isinstance(offset, bool) or not isinstance(offset, (int, float)):
                raise ValueError('Invalid playback offset.')
            video_meta = next((entry for entry in probe.get('streams', [])
                               if entry.get('codec_type') == 'video'), None)
            self._mg73_stage = 'build_shell_sources'
            audio_cmd, video_cmd = ffmpeg_commands(
                path, dimensions, threads=self.threads, audio_rate=audio_rate,
                has_audio=has_audio, duration=probe.get('format', {}).get('duration'),
                start_seconds=offset, source_video=video_meta)
            # MG56_AUDIO_SAFE_PATCH: must remain an independent complete statement.
            from .av_quality_v62856 import unmute_native_audio
            _mg56_pcm = {'status': 'not_checked', 'samples': 0}
            # MG50: restaura o caminho direto da v6.27.40: FFmpeg ->
            # PCM s16le 48 kHz stereo -> NTgCalls SHELL. Sem cache de PCM,
            # mixagem auxiliar, tail, Matroska sidecar ou transcodificacao
            # previa de toda a musica. O video usa o MESMO comando anterior.
            # A alimentacao e feita pelo consumidor nativo, sem relay Python.
            # MG70_PCM_CONTINUITY: conservative compatibility hook.
            # The helper keeps native audio unchanged unless local PCM is eligible.
            # MG73: the previously default-on Python PCM wrapper adds another
            # process between NTgCalls SHELL and FFmpeg. The direct FFmpeg source
            # is the previously working, lower-overhead baseline. The bridge is
            # still available as an explicit opt-in for controlled comparisons.
            if has_audio and os.environ.get('MG73_PCM_BRIDGE', '0').strip() == '1':
                from .audio_continuity_v62770 import local_pcm_bridge_command
                _mg70_cmd = local_pcm_bridge_command(
                    audio_cmd, path=locals().get("probe_path", path),
                    duration=probe.get("format", {}).get("duration"),
                    offset=offset, has_audio=True)
                if _mg70_cmd != audio_cmd:
                    audio_cmd = _mg70_cmd
                    self._mg73_pcm_bridge = True
                    logging.info('MG73 AUDIO | local_pcm_bridge=opt_in | mode=%s', op)
            else:
                logging.info('MG73 AUDIO | direct_ffmpeg=1 | mode=%s', op)
            from ntgcalls import MediaSource
            from pytgcalls.types.raw import (
                AudioParameters, AudioStream, Stream, VideoParameters, VideoStream)
            picture = (VideoStream(MediaSource.SHELL, video_cmd,
                                   VideoParameters(*dimensions)) if dimensions else None)
            # BEHANC_CONSOLIDATED_1_NATIVE: retire historical Python PCM wrappers.
            from .behanc_consolidated.audio import normalize_pcm
            audio_cmd = normalize_pcm(locals().get('_mg55_native_audio_cmd', audio_cmd))
            sound = AudioStream(MediaSource.SHELL, audio_cmd,
                                AudioParameters(bitrate=audio_rate, channels=2))
            stream = Stream(microphone=sound, **{device: picture} if picture else {})
            # Marca a nova geracao antes de entregar ao NTgCalls. Atrasos de
            # StreamEnded da fonte substituida nao devem encerrar o novo video.
            self._stream_start_time = time.monotonic()
            self._mg73_stage = 'native_play'
            try:
                await self._play(stream)
                _mg56_unmute = await unmute_native_audio(self.calls, cid, timeout=2.0)
                logging.info('MG56 AUDIO | source_pcm=%s | native_unmute=%s | has_audio=%s',
                             _mg56_pcm['status'], _mg56_unmute, has_audio)
            except Exception as exc:
                # No ffmpeg command, path, URL, session, or exception message.
                logging.error('MG73 NATIVE | operation=%s | stage=native_play | '
                              'error=%s | bridge=%d | preparation_ms=%d',
                              op, type(exc).__name__[:48], int(self._mg73_pcm_bridge),
                              int((time.monotonic()-_mg73_begin)*1000))
                raise
            self._mg73_stage = 'stream_started'
            self._stream_start_time = time.monotonic()
            self.connected = True
            backend = 'ffmpeg_direct_v40'
            logging.info('MG50 AUDIO | mode=%s | backend=%s | sample_rate=%d | offset=%.2fs',
                         op, backend, audio_rate, float(offset))
            if dimensions:
                logging.info('Video pipeline active: %sx%s@%s fps, track=%s, PCM=%sHz',
                             *dimensions, device, audio_rate)
                self._schedule_video_reannounce(cid)
            self.profile = {'kind': op, 'dimensions': dimensions, 'audio_rate': audio_rate,
                            'audio_backend': backend, 'video_device': device if dimensions else None,
                            'ffmpeg_video_preflight': bool(dimensions) and self.video_preflight}
        # MG20_CHESS_MUSIC_62820: full, verified group-call membership; fail open.
        elif op == 'participants':
            if not self.connected or self.client is None:
                return {'known':False,'complete':False,'reason':'offline'}
            try:
                found = await self._call_members()
                if 'users' not in found:
                    return found
                users = sorted(found['users'])
                return {'known':found['known'],'complete':found['complete'],
                        'users':users if found['complete'] else [],'count':len(users)}
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A transient query failure must never remove a user's queued tracks.
                self._mg20_call_cache=None
                logging.debug('MG20 participant status unavailable: %s',type(exc).__name__)
                return {'known':False,'complete':False,'reason':type(exc).__name__[:50]}
        elif op == 'presence':
            # MG32_VOICE_TRUTH: server membership, not a local connected boolean.
            if not self.connected or self.client is None or self.calls is None:
                return {'joined': False, 'detail': 'worker_not_joined'}
            try:
                # The native binding can lose its call after a crash/restart
                # even if the high-level flag was not cleared.
                native = await asyncio.wait_for(self.calls._binding.calls(), 8)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return {'joined': None, 'detail': 'native_probe_' + type(exc).__name__[:50]}
            if cid not in native:
                self.connected = False
                return {'joined': False, 'detail': 'native_call_missing'}
            try:
                peer_cache = getattr(self.calls, '_cache_user_peer', None)
                peer = peer_cache.get(cid) if peer_cache is not None else None
                if peer is None:
                    return {'joined': None, 'detail': 'join_as_unknown'}
                if isinstance(peer, (int, str)):
                    peer = await self.client.resolve_peer(peer)
                input_call = await asyncio.wait_for(self.calls._app.get_input_call(cid), 10)
                if input_call is None:
                    return {'joined': False, 'detail': 'telegram_call_missing'}
                from pyrogram.raw.functions.phone import GetGroupParticipants
                listing = await asyncio.wait_for(self.client.invoke(GetGroupParticipants(
                    call=input_call, ids=[peer], sources=[], offset='', limit=1)), 10)
                if not getattr(listing, 'participants', None):
                    return {'joined': False, 'detail': 'telegram_peer_missing'}
                return {'joined': True, 'detail': 'telegram_peer_verified'}
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A failed lookup does not prove absence. Preserve media until
                # the server query can be completed safely.
                name = type(exc).__name__
                if 'Flood' in name or 'RetryAfter' in name:
                    raise
                return {'joined': None, 'detail': 'telegram_probe_' + name[:50]}
        elif op == 'probe':
            # This is called by the controller ONLY when there is no playing
            # screen/song. A local connected flag alone cannot prove that the
            # MTProto session is reachable after a Wi-Fi or DNS outage.
            if not self.connected or self.client is None:
                return {'reachable': False, 'detail': 'not_joined'}
            try:
                from pyrogram.raw.functions.updates import GetState
            except ImportError:
                # Do not recycle a healthy native call on older Pyrogram forks.
                return {'skipped': True, 'detail': 'probe_unsupported'}
            try:
                await asyncio.wait_for(self.client.invoke(GetState()), timeout=10)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                details = error_event(exc)
                if details['permanent'] or details['retry_after']:
                    raise
                name = type(exc).__name__
                if (isinstance(exc, (OSError, TimeoutError, ConnectionError))
                        or any(term in name.lower() for term in
                               ('timeout', 'network', 'connection', 'transport', 'socket'))):
                    return {'reachable': False, 'detail': name[:65]}
                raise
            return {'reachable': True, 'joined': bool(self.connected)}
        elif op == 'ensure_audio':
            # Only restore the outgoing native microphone on the active music call.
            # Never join/reconnect, replace the track, or touch /screen.
            if not self.connected or self.profile.get('kind') != 'play_audio':
                return {'reasserted': False, 'reason': 'not_music'}
            from .av_quality_v62856 import unmute_native_audio
            outcome = await unmute_native_audio(self.calls, cid, timeout=2.0)
            return {'reasserted': bool(outcome)}
        elif op == 'pause':
            await self.calls.pause(cid)
        elif op == 'resume':
            await self.calls.resume(cid)
        elif op == 'volume':
            volume = request.get('volume')
            if type(volume) is not int or not 1 <= volume <= 200:
                raise ValueError('Volume must be between 1 and 200.')
            await self.calls.change_volume_call(cid, volume)
        elif op == 'leave':
            if self.connected:
                await asyncio.wait_for(self.calls.leave_call(cid), 30)
            self.connected, self.profile = False, {}
        else:
            raise ValueError('Unknown call operation.')
        return self.profile

    async def close(self):
        if self.calls and self.connected and time.monotonic() >= self.flood_until:
            try:
                await asyncio.wait_for(self.calls.leave_call(self.cfg.chat_id), 5)
            except Exception:
                pass
        if self.client and getattr(self.client, 'is_connected', False):
            try:
                shutdown = self.client.stop if getattr(self.client, 'is_initialized', True) else self.client.disconnect
                await asyncio.wait_for(shutdown(), 5)
            except Exception:
                pass


async def _mg55_snapshot_loop(engine):
    """Once a minute: who is in the group call. Never awaits a call-control RPC."""
    said = None
    while True:
        await asyncio.sleep(60)
        try:
            records, reason = await engine._mg55_participants()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            records, reason = None, type(exc).__name__[:50]
        if reason != said:  # one line per change, never one per minute
            said = reason
            logging.info('CALL TIME | counting state: %s', reason)
        emit(event='mg55_participants', timestamp=time.time(), participants=records, reason=reason,
             self_id=getattr(getattr(engine.client, 'me', None), 'id', None))


# MG97_SCREEN_TELEGRAM_TRACK_VERIFICATION
from .screen97_native import install as _mg97_install_native
_mg97_install_native(NativeEngine)


async def worker():
    # MG_BEHANC_MEDIA_DIAGNOSTICS_62772_NATIVE
    from .media_core_v62772 import install_native as _mg72_native
    _mg72_native(NativeEngine)
    # Third-party stdout must not corrupt the private JSON protocol.
    sys.stdout = sys.stderr
    # Linux releases the session lease if the parent is killed abruptly.
    # PRoot kernels may not support prctl; EOF supervision remains available.
    try:
        import ctypes
        parent = os.getppid()
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, signal.SIGTERM, 0, 0, 0) == 0 and os.getppid() != parent:
            raise RuntimeError('The supervisor exited before call initialization.')
    except (AttributeError, OSError):
        pass
    try:
        # Android lets an app raise its audio threads; elsewhere this is refused.
        # Inherited by the native threads and the FFmpeg decoders.
        os.setpriority(os.PRIO_PROCESS, 0, -10)
    except OSError:
        pass
    try:
        faulthandler.enable(file=sys.stderr, all_threads=True, c_stack=True)
    except TypeError:  # c_stack was added in Python 3.14.
        faulthandler.enable(file=sys.stderr, all_threads=True)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # Core dumps can expose the session.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    reader = asyncio.StreamReader(limit=MAX_REQUEST)
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    boot = json.loads(await asyncio.wait_for(reader.readline(), 30))
    settings = VoiceSettings(**boot['settings'])
    if not settings.ready:
        raise ValueError('An authenticated MTProto companion configuration is required.')
    engine = NativeEngine(settings, boot['data_dir'], int(boot['decoder_threads']),
                          int(boot['frame_rate']), boot.get('video_device'),
                          boot.get('video_preflight'))
    meter = ResourceMeter()

    with session_lease(settings, wait=30), session_lease(
            settings, Path(boot['data_dir']) / 'voice_runtime' / 'session_leases', wait=30):
        health = IndependentHealth(engine, meter)

        async def tick_loop():
            # Independent proof that asyncio still makes scheduling progress.
            while True:
                health.loop_seen = time.monotonic()
                await asyncio.sleep(3)

        # Start native-independent pulses *before* slow Pyrogram imports.
        health.start()
        loop_tick_task = asyncio.create_task(tick_loop())
        queries = set()
        try:
            versions = await engine.start()
            emit(event='ready', versions=versions)
            participant_task = asyncio.create_task(_mg55_snapshot_loop(engine))

            async def handle(request):
                try:
                    value = await engine.execute(request)
                    emit(event='result', id=request['id'], ok=True, value=value, connected=engine.connected)
                except Exception as exc:
                    details = error_event(exc)
                    if request.get('op') in ('play_audio', 'play_video'):
                        stage = getattr(engine, '_mg73_stage', 'unknown')
                        if stage in {'resolve_media','probe_media','video_contract',
                                     'video_preflight','audio_preflight',
                                     'build_shell_sources','native_play','stream_started'}:
                            details['error_stage'] = stage
                        logging.warning('MG73 PLAY FAILED | op=%s stage=%s error=%s',
                                        request['op'], details.get('error_stage', 'unknown'),
                                        type(exc).__name__[:48])
                    if details['retry_after']:
                        engine.flood_until = time.monotonic() + details['retry_after']
                    emit(event='result', id=request['id'], ok=False, **details)
                    return details['permanent']

            while raw := await reader.readline():
                request = json.loads(raw)
                if not isinstance(request, dict) or type(request.get('id')) is not int:
                    raise ValueError('Invalid private call command.')
                if request.get('op') in READ_ONLY:
                    # A slow status query never holds up play, pause or skip.
                    task = asyncio.create_task(handle(request))
                    queries.add(task)
                    task.add_done_callback(queries.discard)
                elif await handle(request):
                    return 78
        finally:
            for task in queries:
                task.cancel()
            if 'participant_task' in locals():
                participant_task.cancel()
                await asyncio.gather(participant_task, return_exceptions=True)
            loop_tick_task.cancel()
            await asyncio.gather(loop_tick_task, return_exceptions=True)
            health.close()
            await engine.close()
    return 0


if __name__ == '__main__':
    try:
        exit_code = asyncio.run(worker())
    except Exception as exc:
        emit(event='fatal', **error_event(exc))
        exit_code = 78
    raise SystemExit(exit_code)
