"""Supervise the native call engine without importing it into the bot process."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import sys
import time

from .network_safety import child_environment

LOG = logging.getLogger('media_guard.voice.supervisor')


# Status queries: they run beside playback commands and may fail alone.
READ_ONLY = frozenset({'participants', 'presence', 'probe', 'probe_video'})


class WorkerUnavailable(RuntimeError):
    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after


class RemoteCallError(RuntimeError):
    def __init__(self, event):
        self.remote_type = str(event.get('error_type') or 'CallError')[:80]
        try:
            self.retry_after = max(0, min(86400, int(event.get('retry_after') or 0)))
        except (TypeError, ValueError, OverflowError):
            self.retry_after = 0
        self.permanent = bool(event.get('permanent'))
        stage = str(event.get('error_stage') or '')[:40]
        self.stage = stage if stage in {'resolve_media','probe_media','video_contract',
            'video_preflight','audio_preflight','build_shell_sources',
            'native_play','stream_started'} else 'unknown'
        super().__init__(self.remote_type + (f' [stage={self.stage}]' if self.stage != 'unknown' else '')
                         + (f'; retry after {self.retry_after}s' if self.retry_after else ''))


class RestartBudget:
    """Persist a circuit breaker across whole-bot restarts and new commands."""
    def __init__(self, path, *, maximum=3, window=900, cooldown=900, base_delay=30, clock=time.time):
        self.path = Path(path)
        self.maximum, self.window, self.cooldown = maximum, window, cooldown
        self.base_delay, self.clock = base_delay, clock
        self.failures, self.until, self.permanent = [], 0.0, ''
        if self.path.exists():
            try:
                state = json.loads(self.path.read_text())
                self.failures = [float(value) for value in state['failures']]
                self.until = float(state['until'])
                self.permanent = str(state.get('permanent') or '')[:80]
            except (OSError, ValueError, TypeError, KeyError):
                # A damaged ledger must not enable an unlimited restart loop.
                self.until = self.clock() + cooldown
                self._save()

    @property
    def wait(self):
        return 86400 if self.permanent else max(0, self.until - self.clock())

    def fail(self, permanent=''):
        now = self.clock()
        self.failures = [value for value in self.failures if now - value < self.window]
        self.failures.append(now)
        self.permanent = permanent or self.permanent
        delay = self.cooldown if len(self.failures) >= self.maximum else min(
            self.cooldown, self.base_delay * 2 ** (len(self.failures) - 1))
        self.until = max(self.until, now + delay)
        self._save()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as file:
            json.dump({'failures': self.failures, 'until': self.until, 'permanent': self.permanent}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.path)


def env_int(key, default, low, high):
    value = int(os.getenv(key, str(default)))
    if not low <= value <= high:
        raise ValueError(f'{key} must be between {low} and {high}.')
    return value


class VoiceProcessDriver:
    def __init__(self, settings, data_dir, log_dir=None, *, worker_command=None):
        self.settings = settings
        self.root = Path(data_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        identity = hashlib.sha256((str(settings.api_id) + ':' + settings.session_string).encode()).hexdigest()[:24]
        budget_file = self.root / 'voice_runtime' / f'restarts_{identity}.json'
        # A fresh boot starts with a fresh budget; old failures must not keep voice dead.
        budget_file.unlink(missing_ok=True)
        self.budget = RestartBudget(budget_file,
            maximum=env_int('VOICE_RESTART_MAX', 5, 1, 10),
            window=env_int('VOICE_RESTART_WINDOW', 600, 60, 86400),
            cooldown=env_int('VOICE_RESTART_COOLDOWN', 60, 30, 86400),
            base_delay=env_int('VOICE_RESTART_DELAY', 5, 2, 300))
        self.rpc_timeout = env_int('VOICE_RPC_TIMEOUT', 120, 10, 120)
        # Startup may load thousands of Pyrogram modules under PRoot; this
        # budget is independent of the latency of normal RPC commands.
        self.startup_timeout = env_int('VOICE_STARTUP_TIMEOUT', 240, 60, 300)
        self.heartbeat_timeout = env_int('VOICE_HEARTBEAT_TIMEOUT', 120, 12, 120)
        self.threads = env_int('SCREEN_DECODER_THREADS', 2, 1, 8)
        self.fps = env_int('SCREEN_FRAME_RATE', 30, 15, 60)
        self.worker_command = worker_command or [sys.executable, '-u', '-m', 'bot.voice_worker_p3']
        self.proc = None
        self._start_lock, self._request_lock = asyncio.Lock(), asyncio.Lock()
        self._pending = {}
        self._serial = 0
        self._generation = 0
        self._expected = set()
        self._tasks = set()
        self._ready = None
        self._exit_task = None
        self._last_beat = 0
        self._startup_stage = 'spawn'
        self._connected = False
        self._end_callback = None
        self.stream_epoch = 0
        self.last_mutation = 0.0
        self.worker_started_at = 0.0
        self._media_kind = ''
        # Rejuvenate only an idle native session; this never interrupts music.
        self.idle_video_refresh = env_int('SCREEN_IDLE_RENEW_SECONDS', 3600, 300, 86400)
        self.recycles = 0
        self.last_recycle_reason = ''
        self.telemetry = {}
        self.last_exit = None
        self.last_reason = ''
        self.versions = {}
        self._stderr = deque(maxlen=12)
        self._secrets = [settings.session_string, settings.api_hash, os.getenv('BOT_TOKEN', '')]
        log_identity = hashlib.sha256(str(self.root).encode()).hexdigest()[:12]
        self._logger = logging.getLogger(f'media_guard.voice.child.{identity}.{log_identity}')
        self._logger.setLevel(logging.INFO)
        if not self._logger.handlers:
            logs = Path(log_dir or self.root / 'voice_logs')
            logs.mkdir(parents=True, exist_ok=True, mode=0o700)
            handler = RotatingFileHandler(logs / 'voice_worker.log', maxBytes=1_000_000,
                                          backupCount=2, encoding='utf-8')
            os.chmod(logs / 'voice_worker.log', 0o600)
            handler.setFormatter(logging.Formatter('%(asctime)s | %(message)s'))
            self._logger.propagate = False
            from .logq import off_loop
            off_loop(self._logger, [handler])  # worker stderr lines never write files on the loop

    @property
    def alive(self):
        return self.proc is not None and self.proc.returncode is None

    @property
    def connected(self):
        return self.alive and self._connected

    def diagnostics(self):
        return {'alive': self.alive, 'connected': self.connected,
                'pid': self.proc.pid if self.alive else None, 'generation': self._generation,
                'last_exit': self.last_exit, 'last_reason': self.last_reason,
                'startup_stage': self._startup_stage,
                'last_heartbeat_age': round(time.monotonic()-self._last_beat, 1) if self.alive and self._last_beat else None,
                'retry_in': int(self.budget.wait), 'permanent_error': self.budget.permanent,
                'failures_in_window': len([t for t in self.budget.failures if time.time()-t < self.budget.window]),
                'versions': self.versions, 'resources': self.telemetry,
                'decoder_threads': self.threads, 'frame_rate_limit': self.fps,
                'recycles': self.recycles, 'last_recycle_reason': self.last_recycle_reason,
                'media_kind': self._media_kind,
                'worker_age_seconds': round(time.monotonic()-self.worker_started_at)
                if self.alive and self.worker_started_at else None}

    def bind_stream_end(self, callback):
        self._end_callback = callback

    def _task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def start(self):
        async with self._start_lock:
            if self.alive:
                return
            if self.budget.wait:
                reason = self.budget.permanent or 'Call engine recovery is cooling down'
                raise WorkerUnavailable(reason, max(1, int(self.budget.wait)))
            self._ready = asyncio.get_running_loop().create_future()
            self._ready.add_done_callback(lambda f: None if f.cancelled() else f.exception())
            self._connected = False
            self.participant_snapshot = None
            self.participant_status = ''
            self.last_reason = ''
            self._startup_stage = 'spawn'
            try:
                self.proc = await asyncio.create_subprocess_exec(*self.worker_command,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, start_new_session=True,
                    cwd=str(Path(__file__).resolve().parent.parent), env=child_environment(), limit=65536)
            except OSError:
                self.budget.fail()
                raise WorkerUnavailable('Could not create the call engine process.') from None
            proc = self.proc
            self._generation += 1
            self.worker_started_at = time.monotonic()
            self._media_kind = ''
            self._last_beat = time.monotonic()
            self._task(self._read_events(proc))
            self._task(self._read_stderr(proc))
            self._exit_task = self._task(self._watch_exit(proc))
            self._task(self._watch_health(proc))
            boot = {'settings': asdict(self.settings), 'data_dir': str(self.root),
                    'decoder_threads': self.threads, 'frame_rate': self.fps,
                    'video_device': os.getenv('SCREEN_VIDEO_DEVICE', 'screen'),
                    'video_preflight': os.getenv('SCREEN_VIDEO_PREFLIGHT', '1').strip() != '0'}
            # Credentials go over a private inherited pipe, never argv or logs.
            proc.stdin.write(json.dumps(boot).encode() + b'\n')
            await proc.stdin.drain()
            try:
                await asyncio.wait_for(asyncio.shield(self._ready), self.startup_timeout)
            except asyncio.CancelledError:
                await self._terminate(proc, expected=True)
                raise
            except asyncio.TimeoutError:
                self.last_reason = 'startup_timeout'
                await self._terminate(proc)
                raise WorkerUnavailable('Call engine initialization timed out.') from None

    async def _read_events(self, proc):
        try:
            while line := await proc.stdout.readline():
                if proc is not self.proc:
                    continue
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError('Invalid call event')
                kind = event.get('event')
                if kind == 'ready':
                    self._startup_stage = 'ready'
                    self.versions = event.get('versions', {})
                    LOG.info('Motor MTProto de voz pronto · %s',
                             'tgcrypto ativo' if self.versions.get('tgcrypto') else 'tgcrypto ausente',
                             extra={'tui': True})
                    if not self._ready.done():
                        self._ready.set_result(True)
                elif kind == 'stage':
                    self._startup_stage = str(event.get('name') or 'unknown')[:80]
                elif kind == 'heartbeat':
                    self._last_beat = time.monotonic()
                    self.telemetry = event.get('resources', {})
                    self._connected = bool(event.get('connected'))
                elif kind == 'mg55_participants':
                    entries = event.get('participants')
                    self.participant_status = str(event.get('reason') or '')[:50]
                    timestamp = event.get('timestamp', 0)
                    if isinstance(entries, list) and len(entries) <= 200 and isinstance(timestamp, (int, float)):
                        self.participant_snapshot = {'participants': entries, 'timestamp': float(timestamp),
                                                     'self_id': event.get('self_id')}
                elif kind == 'disconnected':
                    self._connected = False
                    self.last_reason = str(event.get('reason') or 'call_disconnected')[:80]
                elif kind == 'participant_left':  # MG29_MUSIC_GROUP_FAST_62829
                    callback = getattr(self,'_mg29_participant_left',None)
                    if callback is not None and isinstance(event.get('user_id'),int):
                        self._task(callback(event['user_id']))
                elif kind == 'stream_end':
                    # MG_SCREEN_CONTINUITY_62731: video and microphone tracks
                    # have distinct EOF events. An audio EOF during /screen
                    # does NOT mean the picture finished. Vice versa for /play.
                    stream_kind = event.get('stream_type', 'unknown')
                    if (self._media_kind == 'play_video' and stream_kind == 'audio'):
                        # MG34_SCREEN_SAFE_COMPAT: capture EOF separately from video stream epoch.
                        self.audio_fault_seq = getattr(self, 'audio_fault_seq', 0) + 1
                        self.audio_fault_at = time.monotonic()
                        LOG.warning('MG31 SCREEN | audio_track_ended | video_preserved=1')
                        continue
                    if (self._media_kind == 'play_audio' and stream_kind == 'video'):
                        LOG.debug('MG31 SCREEN | stale_video_end_during_music')
                        continue
                    self.stream_epoch += 1
                    LOG.warning('MG31 SCREEN | stream_end | kind=%s | media=%s | epoch=%d',
                                stream_kind, self._media_kind, self.stream_epoch)
                    if self._end_callback:
                        self._end_callback(self.settings.chat_id)
                elif kind == 'fatal':
                    error = RemoteCallError(event)
                    if error.retry_after:
                        self.budget.until = max(self.budget.until, time.time()+error.retry_after)
                        self.budget._save()
                    if error.permanent:
                        self.budget.permanent = error.remote_type
                    if not self._ready.done():
                        self._ready.set_exception(error)
                elif kind == 'result':
                    request_id = event.get('id')
                    if not isinstance(request_id, (int, str)):
                        raise ValueError('Invalid call result ID')
                    future = self._pending.get(request_id)
                    if future and not future.done():
                        if event.get('ok'):
                            self._connected = bool(event.get('connected', self._connected))
                            future.set_result(event.get('value'))
                        else:
                            error = RemoteCallError(event)
                            if error.retry_after:
                                self.budget.until = max(self.budget.until, time.time()+error.retry_after)
                                self.budget._save()
                            if error.permanent:
                                self.budget.permanent = error.remote_type
                                self.budget._save()
                            future.set_exception(error)
        except (ValueError, UnicodeError, asyncio.LimitOverrunError) as exc:
            self.last_reason = 'invalid_worker_protocol'
            LOG.warning('Call worker protocol rejected: %s', type(exc).__name__)
            await self._terminate(proc)

    async def _read_stderr(self, proc):
        # Chunk reads also handle native logs without newline, with bounded memory.
        pending = ''
        while chunk := await proc.stderr.read(2048):
            pending += chunk.decode(errors='replace')
            if len(pending) > 65536:
                pending = ''
                self._logger.info('[Oversized native log line discarded]')
                continue
            if '\n' not in pending:
                continue
            message, pending = pending.rsplit('\n', 1)
            for secret in self._secrets:
                if secret:
                    message = message.replace(secret, '[REDACTED]')
            from .errors import redact
            message = redact(message).strip()
            self._stderr.append(message[-500:])
            self._logger.info('%s', message)

    async def _watch_exit(self, proc):
        # asyncio Process.wait() may await pipe EOF after the parent died.
        # FFmpeg descendants can keep those pipes open; reap the group first.
        while proc.returncode is None:
            await asyncio.sleep(.5)
        code = proc.returncode
        # Native FFmpeg children may remain alive after SIGSEGV.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        if proc is not self.proc:
            return
        self._connected = False
        self.last_exit = 128 - code if code < 0 else code
        expected = proc.pid in self._expected
        self._expected.discard(proc.pid)
        if not expected:
            self.budget.fail(self.budget.permanent)
            self.last_reason = self.last_reason or ('native_signal' if code < 0 else 'worker_exit')
            LOG.warning('Call engine stopped | exit=%s | reason=%s | retry=%ss',
                        self.last_exit, self.last_reason, int(self.budget.wait))
        error = WorkerUnavailable(f'Call engine stopped (exit={self.last_exit}); main bot remains online.',
                                  max(1, int(self.budget.wait)))
        if self._ready and not self._ready.done():
            self._ready.set_exception(error)
        for future in tuple(self._pending.values()):
            if not future.done():
                future.set_exception(error)
        self._logger.info('EXIT %s', json.dumps(self.diagnostics(), sort_keys=True))

    async def _watch_health(self, proc):
        while proc.returncode is None:
            await asyncio.sleep(3)
            if proc is not self.proc:
                return
            # Startup has its own bounded deadline. Slow native imports must
            # not be mistaken for a dead ready/streaming engine.
            if self._ready is not None and not self._ready.done():
                continue
            heartbeat_age = time.monotonic() - self._last_beat
            # The independent heartbeat proves the process is alive, not that
            # its async engine is responsive. Detect a genuine event-loop stall
            # separately with grace longer than ordinary native RPC timeouts.
            loop_lag = self.telemetry.get('event_loop_lag_seconds')
            if isinstance(loop_lag, (int, float)) and loop_lag > max(
                    self.rpc_timeout + 20, self.heartbeat_timeout):
                self.last_reason = 'native_event_loop_stall'
                LOG.error('Call engine event loop not progressing | age=%.1fs | connected=%s',
                          loop_lag, self._connected)
                await self._terminate(proc)
                return
            if heartbeat_age > self.heartbeat_timeout:
                self.last_reason = 'heartbeat_timeout'
                LOG.error('Call engine heartbeat missed | age=%.1fs | stage=%s | connected=%s',
                          heartbeat_age, self._startup_stage, self._connected)
                await self._terminate(proc)
                return

    async def _terminate(self, proc, expected=False, graceful=False):
        if expected:
            self._expected.add(proc.pid)
        if proc.stdin:
            proc.stdin.close()
        if graceful and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 11)
            except asyncio.TimeoutError:
                pass
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await proc.wait()
        await asyncio.sleep(0)  # Let the exit watcher update the budget first.
        if proc is self.proc and self._exit_task and self._exit_task is not asyncio.current_task():
            await self._exit_task

    async def _recycle_unlocked(self, reason):
        """Regenerate the MTProto/native call generation, without budget penalty.

        Caller must hold _request_lock. Not a forced network reset: every new
        MTProto generation uses the library's normal transport negotiation.
        """
        if not self.alive:
            return
        self.last_recycle_reason = reason
        self.recycles += 1
        LOG.warning('Recreating idle/video call engine | reason=%s | generation=%s',
                    reason, self._generation)
        await self._terminate(self.proc, expected=True, graceful=True)
        self._media_kind = ''
        self._connected = False
        self.telemetry = {}
        await self.start()

    async def recycle_idle(self, reason='idle_mtproto_unreachable'):
        """Reset a proven-unreachable idle worker; never interrupt live media.

        A recycled worker starts disconnected and the controller will join
        only after the existing retry/flood/circuit-breaker checks.
        """
        async with self._request_lock:
            if not self.alive or self._media_kind or self.budget.wait:
                return False
            await self._recycle_unlocked(reason)
            return True

    async def recycle_video(self, reason='video_watchdog'):
        """One explicitly requested bounded native regeneration.

        Screen owns the stream and immediately follows this with play_video;
        no other caller may race the worker during generation replacement.
        """
        async with self._request_lock:
            if self.budget.wait:
                raise WorkerUnavailable('Call engine is cooling down.', max(1, int(self.budget.wait)))
            self.last_mutation = time.monotonic()
            await self._recycle_unlocked(reason)

    async def _rpc(self, op, **values):
        # BEHANC_CONSOLIDATED_1_RPC: retain the original native transaction deadline.
        from .behanc_consolidated.music import native_rpc
        return await native_rpc(self, op, values)

    async def _behanc_rpc_transaction(self, op, **values):
        if op in READ_ONLY:
            if not self.alive or self._ready is None or not self._ready.done():
                raise WorkerUnavailable('Call engine is not running.')
            return await self._query(op, values)
        async with self._request_lock:
            if self.budget.wait:
                raise WorkerUnavailable('Call operations are cooling down; Telegram limits are preserved.',
                                        max(1, int(self.budget.wait)))
            # A long-idle C++/WebRTC instance can retain stale outgoing video
            # tracks despite healthy audio. Create a clean call generation just
            # before the next screen; do not touch a playing song or screen.
            # MG73: never replace an otherwise live call immediately before
            # playback solely because its worker is old. Retain an explicit
            # opt-in for diagnosing a demonstrated stale native generation.
            if (os.getenv('MG73_EAGER_IDLE_RECYCLE', '0').strip() == '1'
                    and op == 'play_video' and self.alive and self.worker_started_at
                    and time.monotonic() - self.worker_started_at >= self.idle_video_refresh
                    and self._media_kind == ''):
                await self._recycle_unlocked('stale_idle_video_generation')
            await self.start()
            self._serial += 1
            if op in ('join', 'silence', 'leave', 'play_video', 'play_audio'):
                self.last_mutation = time.monotonic()
            request_id = self._serial
            proc = self.proc
            future = asyncio.get_running_loop().create_future()
            self._pending[request_id] = future
            try:
                proc.stdin.write(json.dumps(dict(values, id=request_id, op=op)).encode() + b'\n')
                await proc.stdin.drain()
                result = await asyncio.wait_for(future, self.rpc_timeout)
                if op in ('join', 'silence', 'leave'):
                    # P3 join is idempotent; a no-op join must not mark an
                    # active video/song as idle and permit a forced refresh.
                    self._media_kind = (result.get('kind') or '') if isinstance(result, dict) else ''
                elif op in ('play_audio', 'play_video'):
                    self._media_kind = op
                return result
            except asyncio.CancelledError:
                # Prevent a canceled /screen request from starting a ghost stream.
                await self._terminate(proc, expected=True)
                raise
            except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError):
                self.last_reason = 'rpc_timeout_or_broken_pipe'
                await self._terminate(proc)
                raise WorkerUnavailable('Call engine request failed; safely stopped.') from None
            finally:
                self._pending.pop(request_id, None)

    async def _query(self, op, values):
        self._serial += 1
        request_id = self._serial
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            self.proc.stdin.write(json.dumps(dict(values, id=request_id, op=op)).encode() + b'\n')
            await self.proc.stdin.drain()
            return await asyncio.wait_for(future, self.rpc_timeout)
        except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError):
            raise WorkerUnavailable('Call status query failed.') from None
        finally:
            self._pending.pop(request_id, None)

    async def join(self, chat_id):
        return await self._rpc('join', chat_id=chat_id)

    # MG20_CHESS_MUSIC_62820: read-only MTProto participant query.
    async def participants(self, chat_id):
        if self._request_lock.locked() or not self.connected or not self.alive:
            return {'known':False, 'complete':False}
        return await self._rpc('participants', chat_id=chat_id)

    async def presence(self, chat_id):
        # MG32_VOICE_TRUTH: read-only call membership RPC. Never start a worker
        # solely to check status or collide with active /play and /screen RPCs.
        if not self.alive:
            return {'joined': False, 'detail': 'worker_not_alive'}
        if self._request_lock.locked():
            return {'joined': None, 'detail': 'worker_busy'}
        return await self._rpc('presence', chat_id=chat_id)

    async def probe(self, chat_id):
        """Lightweight MTProto server reachability check while idle."""
        if self._request_lock.locked() or not self.alive:
            return {'skipped': True}
        return await self._rpc('probe', chat_id=chat_id)

    async def play_video(self, chat_id, path, profile='quality', start_seconds=0, *,
                         bypass_audio_sidecar=False):
        # MG48: relay an explicit audio-only recovery preference; video settings
        # and the native session stay unchanged until a real replay is needed.
        return await self._rpc('play_video', chat_id=chat_id, path=str(path),
                               profile=profile, start_seconds=float(start_seconds),
                               bypass_audio_sidecar=bool(bypass_audio_sidecar))

    async def play_audio(self, chat_id, path, *, start_seconds=0):
        # MG_AUDIO_RECOVERY_62730: worker already supports start_seconds for both audio/video.
        if isinstance(start_seconds, bool) or not isinstance(start_seconds, (int, float)):
            raise ValueError('Invalid audio resume offset')
        return await self._rpc('play_audio', chat_id=chat_id, path=str(path),
                               start_seconds=float(start_seconds))

    async def ensure_audio(self, chat_id):
        """Bounded native unmute with existing worker only, never spawn a call."""
        if (not self.alive or not self.connected or self._media_kind != 'play_audio'
                or self._request_lock.locked()):
            return False
        response = await self._rpc('ensure_audio', chat_id=chat_id)
        return bool(isinstance(response, dict) and response.get('reasserted'))

    async def silence(self, chat_id):
        if self.budget.wait:
            return await self.close()
        if self.connected:
            return await self._rpc('silence', chat_id=chat_id)

    async def pause(self, chat_id):
        return await self._rpc('pause', chat_id=chat_id)

    async def resume(self, chat_id):
        return await self._rpc('resume', chat_id=chat_id)

    async def volume(self, chat_id, volume):
        return await self._rpc('volume', chat_id=chat_id, volume=volume)

    async def leave(self, chat_id):
        if self.budget.wait:
            return await self.close()
        if self.alive:
            return await self._rpc('leave', chat_id=chat_id)

    async def close(self):
        if self.proc:
            await self._terminate(self.proc, expected=True, graceful=True)
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._connected = False
