"""BEHANC /screen reconnect monitor: bounded, source-preserving, no extra call instance.

Observes the *existing* Screen task. On a confirmed call gap it freezes the playback
position and waits for the ordinary VoiceController to reconnect. A reconnect's
silence stream is then replaced with the previous video at the saved offset.
This is not a WebRTC frame-meter or a guarantee of viewers receiving frames.
"""
from __future__ import annotations
import asyncio
import logging
import os
import time

LOG = logging.getLogger('media_guard.screen98')


def bounded_env(key, default, minimum, maximum):
    try: return min(max(int(os.getenv(key, str(default))), minimum), maximum)
    except (ValueError, TypeError): return default


def valid_source(screen):
    if screen._next_requested or getattr(screen, '_current_kind', '') != 'video':
        return False
    source = getattr(screen, '_current_file', None)
    if source is None: return False
    progressive = getattr(screen, '_current_progressive', None)
    if progressive is not None:
        session = progressive.session
        if getattr(session, 'error', None): return False
        if getattr(session, 'finished', False):
            source = session.file
        elif getattr(session, 'last_progress', time.monotonic()) < time.monotonic() - 70:
            return False
    try:
        from pathlib import Path
        if isinstance(source, (Path, str)) and not str(source).startswith('http://127.0.0.1:'):
            return Path(source).is_file() and Path(source).stat().st_size > 0
        return str(source).startswith('http://127.0.0.1:')
    except (OSError, ValueError): return False


def install(Screen):
    if getattr(Screen, '_mg98_screen_installed', False): return
    required = ('_monitor_live', '_play_with_profile', 'position', '_edit_live', '_current_file')
    # _current_file is an instance attribute, not a class method.
    if any(not hasattr(Screen, attr) for attr in required[:4]):
        raise RuntimeError('MG98 SAFE STOP: incompatible Screen class')
    prior = Screen._monitor_live
    old_text = Screen._live_text
    original_play = Screen._play_with_profile

    async def play(self, file, *, start_seconds=0):
        # Explicit opt-in for CPU-limited Android PRoot devices. 480p@30
        # costs fewer colorspace/scaling cycles than 720p@30, while keeping
        # the audio sample-rate unchanged. Never downshift silently.
        if (os.getenv('MG98_SCREEN_SMOOTH_MODE', '0') == '1' and
                getattr(self, '_active_profile', '') == 'auto'):
            self._active_profile = 'balanced'
            LOG.info('MG98 SCREEN | smooth_mode=balanced | output<=854x480@30 | audio_unchanged=1')
        return await original_play(self, file, start_seconds=start_seconds)

    def live_text(self):
        text = old_text(self)
        recovery = getattr(self, '_mg98_reconnect_state', '')
        if recovery:
            if recovery in ('waiting for call','replaying video'):
                text=text.replace('SCREEN | LIVE |', 'SCREEN | RECONNECTING |', 1)
            text += '\nReconnect recovery: ' + recovery
        return text

    async def monitor(self, playback_limit):
        if getattr(self, '_current_kind', '') != 'video' or os.getenv('MG98_SCREEN_RECOVERY', '1') == '0':
            return await prior(self, playback_limit)
        from .link_media import LinkMediaError
        grace = bounded_env('MG98_SCREEN_REJOIN_GRACE', 240, 30, 900)
        max_restores = bounded_env('MG98_SCREEN_RESTORES_PER_ITEM', 3, 1, 5)
        gap_samples = 0
        restore_count = 0
        disconnect_at = None
        saved_offset = None
        initial_driver = getattr(self.s.voice, 'driver', None)
        previous_driver_id = id(initial_driver)
        inner = asyncio.create_task(prior(self, playback_limit), name='mg98_screen_original')
        try:
            while True:
                if inner.done():
                    try:
                        result = await inner
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        # Underlying MG32 may end before our polling sees a gap.
                        is_call_loss = ('disconnect' in str(exc).lower() or
                                        'not advertised' in str(exc).lower() or
                                        (not getattr(self.s.voice, 'connected', False) and
                                         type(exc).__name__ in ('WorkerUnavailable','RemoteCallError','LinkMediaError')))
                        if not is_call_loss or not valid_source(self):
                            raise
                        LOG.warning('MG98 SCREEN | monitor_disconnected | reason=%s', type(exc).__name__)
                        disconnect_at = disconnect_at or time.monotonic()
                        saved_offset = self.position() if saved_offset is None else saved_offset
                    else:
                        driver_now = getattr(self.s.voice, 'driver', None)
                        # A premature, normal return while the call has left
                        # must not discard the media and its downloaded file.
                        still_remaining = self.position() < playback_limit - 9
                        connection_lost = (not getattr(self.s.voice, 'connected', False) or
                                           (driver_now is not None and
                                            (not getattr(driver_now, 'connected', True) or
                                             getattr(driver_now, '_media_kind', 'play_video') != 'play_video')))
                        if not (still_remaining and connection_lost and valid_source(self)):
                            return result
                        disconnect_at = disconnect_at or time.monotonic()
                        saved_offset = self.position() if saved_offset is None else saved_offset
                        LOG.warning('MG98 SCREEN | premature_monitor_return | holding_source=1')
                driver = getattr(self.s.voice, 'driver', None)
                connected = bool(getattr(self.s.voice, 'connected', False) and driver is not None and
                                 getattr(driver, 'connected', True) and getattr(driver, 'alive', True))
                track_active = connected and getattr(driver, '_media_kind', '') == 'play_video'
                if not connected:
                    gap_samples += 1
                elif not track_active and time.monotonic() - getattr(self, '_started', 0) > 4:
                    gap_samples += 1
                else:
                    gap_samples = 0
                if disconnect_at is None and gap_samples >= 2:
                    if not valid_source(self):
                        LOG.warning('MG98 SCREEN | source_unavailable | action=ordinary_cleanup')
                        return await inner
                    saved_offset = self.position()
                    disconnect_at = time.monotonic()
                    LOG.warning('MG98 SCREEN | media_lost | saved_offset=%.2f driver_media=%s',
                                saved_offset, getattr(driver, '_media_kind', 'unknown'))
                if disconnect_at is not None:
                    if restore_count >= max_restores:
                        raise LinkMediaError('Screen reached its bounded call-reconnect limit.')
                    if not valid_source(self) or getattr(self, '_next_requested', False):
                        raise LinkMediaError('Screen source no longer available during call reconnect.')
                    if not inner.done():
                        # Stop the previous watchdog; only one task owns seek/replay.
                        inner.cancel()
                        await asyncio.gather(inner, return_exceptions=True)
                    # Freeze the playback timeline while the call is unavailable.
                    self._paused = True
                    self._paused_since = self._started + max(0.0, saved_offset - self._offset)
                    self._state = 'reconnecting'
                    self._mg98_reconnect_state = 'waiting for call'
                    await self._edit_live()
                    until = disconnect_at + grace
                    while time.monotonic() < until:
                        if getattr(self, '_next_requested', False) or not valid_source(self):
                            raise LinkMediaError('Screen stopped while awaiting call reconnect.')
                        driver = getattr(self.s.voice, 'driver', None)
                        if (self.s.voice.connected and driver is not None and
                                getattr(driver, 'connected', True) and getattr(driver, 'alive', True)):
                            break
                        await asyncio.sleep(1)
                    else:
                        raise LinkMediaError('Screen call did not reconnect before bounded grace interval.')
                    if getattr(self, '_playlist_deadline', 0) and time.monotonic() >= self._playlist_deadline:
                        raise LinkMediaError('Playlist time limit reached during reconnect.')
                    # This is a *new* native video stream. Do not assume a silent
                    # join automatically reattaches the former rawvideo pipe.
                    position = max(0.0, float(saved_offset))
                    duration = getattr(self, '_duration', None)
                    if duration:
                        position = min(position, max(0.0, float(duration) - 2))
                    self._mg98_reconnect_state = 'replaying video'
                    LOG.warning('MG98 SCREEN | call_restored | replay_offset=%.2f driver_changed=%s',
                                position, id(driver) != previous_driver_id)
                    try:
                        await self._play_with_profile(self._current_file, start_seconds=position)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        LOG.warning('MG98 SCREEN | replay_failed | cause=%s', type(exc).__name__)
                        raise
                    restore_count += 1
                    self._offset = position
                    self._started = time.monotonic()
                    self._paused = False
                    self._paused_since = 0.0
                    self._end_epoch = getattr(driver, 'stream_epoch', 0)
                    self._state = 'live'
                    self._mg98_reconnect_state = f'restored {restore_count}/{max_restores}'
                    try:
                        from .video_health_v579 import VideoFlowGuard
                        self._video_guard = VideoFlowGuard(start=self._started)
                    except (ImportError, AttributeError):
                        pass
                    LOG.info('MG98 SCREEN | resumed | offset=%.2f | restored=%d | track=screen',
                             position, restore_count)
                    await self._edit_live()
                    inner = asyncio.create_task(prior(self, playback_limit), name='mg98_screen_resumed')
                    previous_driver_id = id(driver)
                    disconnect_at = None
                    saved_offset = None
                    gap_samples = 0
                await asyncio.sleep(1)
        finally:
            if not inner.done():
                inner.cancel()
                await asyncio.gather(inner, return_exceptions=True)
            self._mg98_reconnect_state = ''

    Screen._monitor_live = monitor
    Screen._live_text = live_text
    Screen._play_with_profile = play
    Screen._mg98_screen_installed = True
    LOG.info('MG98 SCREEN | installed | rejoin_grace=%ss | max_replays=%s | source_preserved=1',
             bounded_env('MG98_SCREEN_REJOIN_GRACE', 240, 30, 900),
             bounded_env('MG98_SCREEN_RESTORES_PER_ITEM', 3, 1, 5))
