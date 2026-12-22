"""Optional, non-disruptive group-call controller with an MTProto companion account.

Telegram Bot API alone cannot join group voice calls. This module requires a
separately authenticated MTProto session and native PyTgCalls wheels (Linux or Ubuntu/PRoot).
"""
import asyncio
import inspect
import logging
import os
import time
from dataclasses import dataclass
from .voice_process import VoiceProcessDriver, WorkerUnavailable, RemoteCallError  # BEHANC_VOICE_62850
from .voice_resilience_v6257 import IdleCallVerifier
from . import voice_presence_v62832 as _v32

LOGGER = logging.getLogger('media_guard.voice')


@dataclass
class VoiceSettings:
    api_id: int = 0
    api_hash: str = ''
    session_string: str = ''
    chat_id: int = 0
    on_seconds: int = 50 * 60
    rest_seconds: int = 10 * 60

    @classmethod
    def load(cls):
        def seconds(key, default, low, high):
            value = int(os.environ.get(key, default))
            if not low <= value <= high: raise ValueError(f'{key} outside {low}..{high}')
            return value
        return cls(int(os.getenv('VOICE_API_ID') or 0), os.getenv('VOICE_API_HASH','').strip(),
                   os.getenv('VOICE_SESSION_STRING','').strip(), int(os.getenv('VOICE_CHAT_ID') or 0),
                   seconds('VOICE_ON_SECONDS',3000,300,86400),
                   seconds('VOICE_REST_SECONDS',600,600,86400))

    @property
    def ready(self):
        return bool(self.api_id and self.api_hash and self.session_string and self.chat_id < 0)


async def wait_result(result):
    return await result if inspect.isawaitable(result) else result


def flood_seconds(exc):
    """Respect actual Telegram cooldowns, including Pyrogram FloodWait values."""
    delay = getattr(exc, 'retry_after', 0)
    if isinstance(delay, (int, float)) and delay > 0:
        return min(86400, int(delay) + 1)
    name = type(exc).__name__.lower()
    if 'flood' not in name and 'retryafter' not in name:
        return None
    for attr in ('value','seconds','retry_after','x'):
        value = getattr(exc, attr, None)
        if hasattr(value, 'total_seconds'): value = value.total_seconds()
        if isinstance(value, (int, float)) and value > 0:
            return min(86400, int(value)+5)
    return 900


class VoiceController:
    def __init__(self, service, settings=None, driver=None, clock=None):
        self.s = service
        self.cfg = settings or VoiceSettings.load()
        self.driver = driver
        self.clock = clock or time.monotonic
        self.connected = False
        self.mode = 'off'
        self.state = 'disabled'
        self.error = ''
        self.joined_at = 0
        self.resume_at = 0
        self.flood_until = 0
        self.last_attempt = -60
        self.retry = 30
        self._applied_at = None
        self._wakeup = asyncio.Event()
        self._running = False
        self._idle_verifier = IdleCallVerifier()
        self._be50_remote_logged = {}  # BEHANC_VOICE_62850
        _v32.initialize(self)  # MG32_VOICE_TRUTH

    def status(self):
        return _v32.status_line(self)

    def _engine_status(self):
        if not self.driver or not hasattr(self.driver, 'diagnostics'):
            return ''
        info = self.driver.diagnostics()
        resources = info['resources']
        return (f"\nEngine: isolated | PID: {info['pid']} | last exit: {info['last_exit']}"
                f" | recovery: {info['retry_in']}s\nCPU (100% = one core): "
                f"{resources.get('cpu_percent_one_core', 'unavailable')}% | "
                f"RAM: {resources.get('rss_mb', 'unavailable')} MB")

    async def set_mode(self, chat_id, mode):
        if chat_id != self.cfg.chat_id or not self.cfg.ready:
            raise ValueError('Voice is not configured for this group. Check VOICE_* variables.')
        if mode not in ('auto','join','off'):
            raise ValueError('Use /call join, /call auto, /call leave, or /call status.')
        value = 'manual' if mode == 'join' else mode
        # Persistent setting, but never store the MTProto authentication string in SQLite.
        await self.s.db.execute('''INSERT INTO voice_controls(chat_id,mode,updated_at) VALUES (?,?,?)
            ON CONFLICT(chat_id) DO UPDATE SET mode=excluded.mode,updated_at=excluded.updated_at''',
            (chat_id,value,time.time()))
        self.mode = value
        _v32.manual_request(self, value)
        self._wakeup.set()
        return self.status()

    async def _desired(self):
        if not self.cfg.ready: return 'off', None
        row = await self.s.db.query('SELECT mode, updated_at FROM voice_controls WHERE chat_id=?',
                                    (self.cfg.chat_id,), one=True)
        if row:
            return row['mode'], row['updated_at']
        # Fresh configured deployments join at startup. An explicitly saved
        # /call leave/off always takes precedence after a restart.
        initial = 'manual' if os.getenv('VOICE_AUTOJOIN_ON_START', '1').strip() == '1' else 'off'
        return initial, None

    async def step(self):
        now = self.clock()
        mode, updated = await self._desired()
        changed = updated != self._applied_at
        self._applied_at, self.mode = updated, mode
        _v32.reconcile_generation(self, now)
        if changed and mode in ('manual','auto') and not self.connected:
            self.resume_at = max(now, self.flood_until, now + _v32.worker_retry(self))
        if (self.connected and hasattr(self.driver, 'connected') and not self.driver.connected
                and (not getattr(self.driver, 'alive', True) or
                     now-getattr(self.driver, 'last_mutation', -1e10) > 20)):
            self.connected = False
            self.state = 'engine_disconnected'
            self._idle_verifier.reset(now)
            self.resume_at = max(now + 45, self.flood_until)
        if (not self.connected and mode in ('manual', 'auto') and isinstance(self.driver, VoiceProcessDriver)
                and self.driver.connected):
            # A play command already rejoined the call: nothing left to join.
            self.connected, self.state = True, 'connected'
            self.joined_at, self.retry, self.error = now, 30, ''
            self._idle_verifier.reset(now)
            _v32.mark_join(self, now)
        if mode == 'off':
            if self.connected:
                try: await self.driver.leave(self.cfg.chat_id)
                except Exception as exc:
                    # MG33_VOICE_LEAVE_IDEMPOTENT: leaving an already-left call is success.
                    if type(exc).__name__ == 'RemoteCallError' and 'NotInCallError' in str(exc):
                        self.error = ''
                    else:
                        self.error = type(exc).__name__
            self.connected, self.state = False, 'off'
            return
        if not self.cfg.ready:
            self.state = 'not_configured'
            return
        # Active media owns the call: do not trigger the automatic rest cycle mid-stream.
        screen = getattr(self.s, 'screen', None)
        music = getattr(self.s, 'music', None)
        owner = getattr(self.s, 'call_owner', None)
        media_active = bool((owner is not None and owner.owner is not None) or
                            (screen is not None and screen.busy) or
                            (music is not None and (music.current or music.queue)))
        await _v32.reconcile_presence(self, now, mode)
        if self.connected and mode == 'auto' and media_active:
            self.joined_at = now
            self.state = 'media_active'
            return
        if self.connected and mode == 'auto' and now-self.joined_at >= self.cfg.on_seconds:
            if now < self.resume_at:
                self.state = 'disconnect_wait'
                return
            try:
                await self.driver.leave(self.cfg.chat_id)
            except Exception as exc:
                self.resume_at = now + max(60, flood_seconds(exc) or 0)
                self.error = type(exc).__name__
                self.state = 'disconnect_retry'
                return
            self.connected = False
            self.resume_at = now + self.cfg.rest_seconds
            self.state = 'resting'
            return
        if self.connected:
            # An idle worker can retain a stale local "connected" flag after
            # a network outage. Check Telegram MTProto periodically, never
            # during active playback, and require repeated failures.
            if not media_active and self.driver:
                verdict = await self._idle_verifier.check(self.driver, self.cfg.chat_id, now)
                if verdict == 'recover':
                    recovered = False
                    try:
                        if hasattr(self.driver, 'recycle_idle'):
                            recovered = await self.driver.recycle_idle('idle_mtproto_unreachable')
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.error = type(exc).__name__
                        LOGGER.warning('Idle MTProto recovery deferred: %s', type(exc).__name__)
                    if recovered:
                        self._idle_verifier.mark_recycled(now)
                    else:
                        self._idle_verifier.reset(now)
                    if recovered or not getattr(self.driver, 'alive', True):
                        self.connected = False
                        self.resume_at = max(now + self._idle_verifier.rejoin_delay, self.flood_until)
                        self.state = 'reconnecting'
                        return
            self.state = 'connected'
            return
        if now < self.resume_at:
            self.state = 'cooldown'
            return
        if now - self.last_attempt < 45:
            self.state = 'rate_limited'
            return
        self.last_attempt = now
        try:
            if self.driver is None:
                self.driver = VoiceProcessDriver(self.cfg, self.s.config.data_dir, self.s.config.log_dir)
                await self.driver.start()
            await self.driver.join(self.cfg.chat_id)
            self.connected, self.state = True, 'connected'
            self.joined_at, self.retry, self.error = now, 30, ''
            self._idle_verifier.reset(now)
            self.flood_until = 0
            _v32.mark_join(self, now)
        except Exception as exc:
            self.connected, self.state = False, 'retrying'
            self.error = type(exc).__name__
            flood = flood_seconds(exc)
            if flood:
                self.flood_until = now+flood
            # Respect the worker's persisted circuit cooldown. A deferred
            # request is not another new crash and must not multiply retries.
            requested = max(0, int(getattr(exc, 'retry_after', 0) or 0))
            self.resume_at = now + max(self.retry, flood or 0, requested)
            if not requested:
                self.retry = min(300, self.retry*2)
            if isinstance(exc, WorkerUnavailable):
                LOGGER.warning('Voice retry deferred | reason=%s | retry_in=%.0fs',
                               type(exc).__name__, max(0, self.resume_at-now))
            elif isinstance(exc, RemoteCallError):
                # Preserve upstream circuit breaker / retry_after, do not retry
                # here or change any live stream. Report FIRST event in full;
                # bound identical transient log repetition for 15 minutes.
                label = exc.remote_type[:64]
                self.error = 'RemoteCallError:' + label
                fingerprint = (label, bool(exc.permanent))
                last = self._be50_remote_logged.get(fingerprint, float('-inf'))
                if exc.permanent or now - last >= 900:
                    self._be50_remote_logged[fingerprint] = now
                    LOGGER.exception('Voice remote join failure | remote=%s permanent=%s retry_in=%.0fs',
                                     label, exc.permanent, max(0, self.resume_at-now))
                else:
                    LOGGER.debug('Voice remote retry retained | remote=%s retry_in=%.0fs',
                                 label, max(0, self.resume_at-now))
            else:
                LOGGER.exception('Voice join failed | retry_in=%.0fs', max(0, self.resume_at-now))
            if self.driver and not isinstance(self.driver, VoiceProcessDriver) and (not getattr(self.driver, 'calls', None)):
                self.driver = None

    async def run(self):
        self._running = True
        try:
            while True:
                try: await self.step()
                except asyncio.CancelledError: raise
                except Exception as exc:
                    self.state = 'error'
                    self.error = type(exc).__name__
                    self.resume_at = self.clock()+120
                    LOGGER.exception('Voice worker error')
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=3)
                    self._wakeup.clear()
                except asyncio.TimeoutError:
                    pass
        finally:
            self._running = False
            if self.driver:
# MG26_PHILOSOPHY_MINIMAL: suppress benign shutdown leave when already absent.
                if self.connected:
                    try: await self.driver.leave(self.cfg.chat_id)
                    except Exception as exc:
                        msg=str(exc)
                        if type(exc).__name__=='RemoteCallError' and 'NotInCallError' in msg:
                            LOGGER.info('Voice shutdown leave skipped | already out of call')
                        else:
                            LOGGER.exception('Voice leave failed during shutdown')
                await self.driver.close()
            self.connected = False
