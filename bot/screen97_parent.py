"""MG97: verify Telegram video publication while /screen is marked live.

This does not assert viewer FPS, video receipt, or WebRTC health. If the native
participant list gives no reliable answer, playback is preserved and marked
unverified. Only repeated *positive absence* of the selected outgoing track
may cause one bounded regeneration of the same file/profile.
"""
import asyncio
import logging
import os
import time

LOG = logging.getLogger('media_guard.screen97')


def config_int(name, default, low, high):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return max(low, min(high, value))


def observation(outcome):
    if not isinstance(outcome, dict) or outcome.get('supported') is not True:
        return 'UNVERIFIED'
    return 'ADVERTISED' if outcome.get('advertised') is True else 'NOT_ADVERTISED'


class PublicationGate:
    """Require two consecutive server-confirmed misses; replay at most once."""
    def __init__(self):
        self.misses = 0
        self.replayed = False

    def feed(self, status):
        if status != 'NOT_ADVERTISED':
            self.misses = 0
            return 'continue'
        self.misses += 1
        if self.misses < 2:
            return 'continue'
        self.misses = 0
        if self.replayed:
            return 'abort'
        self.replayed = True
        return 'recover'

    def reset_after_seek(self):
        self.misses = 0


def install(Driver, Screen):
    if getattr(Screen, '_mg97_installed', False):
        return

    async def probe_video(self):
        if not self.alive or self._media_kind != 'play_video':
            return {'supported': False, 'detail': 'not_active'}
        # Existing _rpc transport serializes with stream replacement, does not
        # start a second engine, and respects RestartBudget.
        return await self._rpc('probe_video', chat_id=self.settings.chat_id)

    Driver.probe_video = probe_video
    original_monitor = Screen._monitor_live
    original_live = Screen._live_text

    async def wait_or_done(task, seconds):
        # Never add artificial delays when an item ends while a probe sleeps.
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def live_text(self):
        output = original_live(self)
        stage = getattr(self, '_mg97_publication', 'UNVERIFIED')
        note = getattr(self, '_mg97_detail', 'not yet checked')
        if getattr(self, '_current_kind', '') != 'video':
            return output
        if stage == 'NOT_ADVERTISED':
            output = output.replace('SCREEN | LIVE |', 'SCREEN | VIDEO NOT PUBLISHED |', 1)
        elif stage == 'UNVERIFIED':
            output = output.replace('SCREEN | LIVE |', 'SCREEN | VIDEO UNVERIFIED |', 1)
        suffix = f'\nTelegram outgoing video: {stage} ({note})\n'
        needle = 'Local video pipe:'
        at = output.find(needle)
        if at >= 0:
            end = output.find('\n', at)
            return output[:end] + suffix.rstrip('\n') + output[end:] if end >= 0 else output + suffix
        return output + suffix

    async def monitor(self, playback_limit):
        if getattr(self, '_current_kind', '') != 'video' or os.getenv('MG97_VIDEO_VERIFY', '1') == '0':
            return await original_monitor(self, playback_limit)
        self._mg97_publication = 'UNVERIFIED'
        self._mg97_detail = 'checking Telegram track'
        gate = PublicationGate()
        self._mg97_recovered = False
        original_task = asyncio.create_task(original_monitor(self, playback_limit), name='mg97_original_screen_monitor')
        initial_driver = getattr(self.s.voice, 'driver', None)
        latest_epoch = (getattr(initial_driver, 'stream_epoch', 0), self._started)
        interval = config_int('MG97_VIDEO_PROBE_INTERVAL', 7, 5, 20)
        try:
            # Avoid querying while the native connection is still initializing.
            await wait_or_done(original_task, 6)
            while not original_task.done():
                driver = getattr(self.s.voice, 'driver', None)
                if (driver is None or getattr(self, '_paused', False)
                        or getattr(self, '_state', None) != 'live'
                        or getattr(self, '_current_kind', None) != 'video'
                        or not getattr(self.s.voice, 'connected', False)
                        or not getattr(driver, 'alive', False)):
                    await wait_or_done(original_task, interval)
                    continue
                epoch = (getattr(driver, 'stream_epoch', 0), self._started)
                if epoch != latest_epoch:
                    latest_epoch = epoch
                    gate.reset_after_seek()
                    await wait_or_done(original_task, 6)
                    if original_task.done():
                        break
                try:
                    outcome = await asyncio.wait_for(driver.probe_video(), timeout=12)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    outcome = {'supported': False, 'detail': 'transport_' + type(exc).__name__[:40]}
                stage = observation(outcome)
                self._mg97_publication = stage
                self._mg97_detail = str(outcome.get('detail', 'unknown'))[:52]
                LOG.info('MG97 VIDEO | publication=%s | device=%s | reason=%s | epoch=%s',
                         stage, outcome.get('device', 'unknown'), self._mg97_detail, epoch)
                verdict = gate.feed(stage)
                if verdict in ('recover', 'abort'):
                    LOG.warning('MG97 VIDEO | track_absent_confirmed | action=%s | replay_used=%s',
                                verdict, self._mg97_recovered)
                    if verdict == 'abort' or self._recoveries >= self._recovery_limit:
                        original_task.cancel()
                        await asyncio.gather(original_task, return_exceptions=True)
                        from .link_media import LinkMediaError
                        raise LinkMediaError('Telegram did not advertise the video track after bounded recovery. '
                                             'Check call permissions, SCREEN_VIDEO_DEVICE and /callhealth.')
                    self._mg97_recovered = True
                    original_task.cancel()
                    await asyncio.gather(original_task, return_exceptions=True)
                    if self._paused or self._next_requested:
                        return
                    remaining = max(0, playback_limit - self.position())
                    if remaining < 26:
                        return
                    await self._regenerate_video('telegram_video_track_not_advertised')
                    playback_limit = remaining
                    original_task = asyncio.create_task(original_monitor(self, playback_limit), name='mg97_screen_monitor_replay')
                    latest_epoch = (getattr(driver, 'stream_epoch', 0), self._started)
                    await wait_or_done(original_task, 8)
                    continue
                # Timer/seek behavior remains owned by the original monitor.
                # Once Telegram shows the track, asking every few seconds only
                # competes with the stream for the same connection.
                await wait_or_done(original_task, 60 if stage == 'ADVERTISED' else interval)
            return await original_task
        finally:
            if not original_task.done():
                original_task.cancel()
                await asyncio.gather(original_task, return_exceptions=True)

    Screen._live_text = live_text
    Screen._monitor_live = monitor
    Screen._mg97_installed = True
