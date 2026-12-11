"""MG99: conservative safeguards around a crashed isolated native call worker.

A native SIGSEGV (exit=139) is NOT repaired by Python.  This module prevents
secondary cleanup RPCs against dead workers and supplies opt-in resource-based
stabilization on the *next* video stream. Never creates a second MTProto process.
"""
from __future__ import annotations
import asyncio
import logging
import os
import time

LOG = logging.getLogger('media_guard.mg99_call')


def optional_stable_profile(driver, profile, *, enabled=None, pressure_limit=85):
    if enabled is None:
        enabled = os.getenv('MG99_SCREEN_ADAPTIVE', '0') == '1'
    if not enabled or profile not in ('quality', 'auto') or driver is None:
        return profile
    data = getattr(driver, 'telemetry', {}) or {}
    resources = data.get('resources', data) if isinstance(data, dict) else {}
    cpu = resources.get('cpu_percent_capacity') if isinstance(resources, dict) else None
    # No downshift based on a SIGSEGV alone; it is not necessarily due to load.
    # Nor treat absent/incomplete /proc metrics as an overload signal.
    if isinstance(cpu, (int, float)) and not isinstance(cpu, bool) and cpu >= pressure_limit:
        return 'balanced'
    return profile


def install(VoiceProcessDriver, Screen):
    if getattr(VoiceProcessDriver, '_mg99_guard', False):
        return
    if not callable(getattr(VoiceProcessDriver, 'silence', None)):
        raise RuntimeError('MG99 SAFE STOP: no native silence RPC wrapper')
    if not callable(getattr(Screen, '_play_with_profile', None)):
        raise RuntimeError('MG99 SAFE STOP: missing /screen player')
    old_silence = VoiceProcessDriver.silence
    old_play = Screen._play_with_profile
    old_monitor = Screen._monitor_live
    old_watch_exit = VoiceProcessDriver._watch_exit

    async def dead_worker_safe_silence(self, chat_id):
        if not getattr(self, 'alive', False):
            LOG.info('MG99 CALL | cleanup_silence_skipped | worker_dead=1 | last_exit=%s',
                     getattr(self, 'last_exit', None))
            return False
        try:
            return await old_silence(self, chat_id)
        except Exception as exc:
            # Only suppress a terminal WorkerUnavailable when the process died
            # between the alive check and the RPC. All healthy-worker errors
            # propagate and ordinary asyncio cancellations are untouched.
            from .voice_process import WorkerUnavailable
            if isinstance(exc, WorkerUnavailable) and not getattr(self, 'alive', False):
                LOG.info('MG99 CALL | cleanup_race_suppressed | last_exit=%s',
                            getattr(self, 'last_exit', None))
                return False
            raise

    async def stabilized_play(self, file, *, start_seconds=0):
        driver = getattr(getattr(self, 's', None), 'voice', None)
        driver = getattr(driver, 'driver', None)
        current = getattr(self, '_active_profile', 'auto')
        selected = optional_stable_profile(driver, current)
        changed = selected != current
        if changed:
            # An explicit opt-in: keep 30 fps/48 kHz but reduce pixel workload.
            self._active_profile = selected
            LOG.warning('MG99 SCREEN | cpu_pressure | next_stream_profile=%s | opt_in=1', selected)
        try:
            return await old_play(self, file, start_seconds=start_seconds)
        finally:
            if changed:
                self._active_profile = current

    async def monitor_after_native_cancellation(self, playback_limit):
        """One extra recovery for orphan-cancelled inner monitors after SIGSEGV.

        An explicit /screen stop always propagates cancellation. A cancelled
        inner watchdog is only retried if the native engine is confirmed dead,
        the local source still exists and there is meaningful playback left.
        """
        try:
            return await old_monitor(self, playback_limit)
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if current_task is None or current_task.cancelling():
                raise
            voice = getattr(self.s, 'voice', None)
            driver = getattr(voice, 'driver', None)
            if (driver is None or
                (getattr(driver, 'alive', False) and getattr(voice, 'connected', False)) or
                getattr(driver, 'last_exit', None) != 139 or
                getattr(self, '_current_kind', '') != 'video' or
                getattr(self, '_next_requested', False)):
                raise
            from .mg98_screen import valid_source
            if not valid_source(self):
                raise
            position = max(0.0, self.position())
            if position >= playback_limit - 6:
                raise
            self._paused = True
            self._paused_since = self._started + max(0.0, position - self._offset)
            self._state = 'reconnecting'
            self._mg98_reconnect_state = 'waiting for call'
            LOG.warning('MG99 CALL | orphan_watchdog_cancel | native_exit=139 | position=%.1f | recovery=1',
                        position)
            timeout = min(240, max(30, int(os.getenv('MG98_SCREEN_REJOIN_GRACE', '240'))))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if current_task.cancelling() or getattr(self, '_next_requested', False) or not valid_source(self):
                    raise asyncio.CancelledError()
                driver = getattr(voice, 'driver', None)
                if (getattr(voice, 'connected', False) and driver is not None and
                        getattr(driver, 'alive', False) and getattr(driver, 'connected', False)):
                    break
                await asyncio.sleep(1)
            else:
                from .link_media import LinkMediaError
                raise LinkMediaError('Call engine did not rejoin before recovery timeout.')
            length = getattr(self, '_duration', None)
            if length:
                position = min(position, max(0.0, float(length) - 2))
            if getattr(self, '_playlist_deadline', 0) and time.monotonic() >= self._playlist_deadline:
                from .link_media import LinkMediaError
                raise LinkMediaError('Playlist deadline reached during native call recovery.')
            self._mg98_reconnect_state = 'replaying video'
            await self._play_with_profile(self._current_file, start_seconds=position)
            self._offset, self._started = position, time.monotonic()
            self._paused, self._paused_since = False, 0.0
            self._end_epoch = getattr(driver, 'stream_epoch', 0)
            self._state = 'live'
            self._mg98_reconnect_state = 'restored 1/1'
            LOG.info('MG99 CALL | orphan_recovery_resumed | offset=%.1f | native_exit=139', position)
            try:
                # Re-arm the actual source watchdog rather than pretending the
                # earlier epoch still represents current transmitted frames.
                from .screen import VideoFlowGuard
                self._video_guard = VideoFlowGuard(start=self._started)
            except (ImportError, AttributeError):
                pass
            try:
                return await old_monitor(self, playback_limit)
            finally:
                self._mg98_reconnect_state = ''

    async def classify_native_exit(self, proc):
        await old_watch_exit(self, proc)
        if getattr(self, 'last_exit', None) == 139:
            snapshot = getattr(self, 'telemetry', {}) or {}
            resources = snapshot.get('resources', snapshot) if isinstance(snapshot, dict) else {}
            try:
                from .native_guard_v62881 import report_sigsegv
                report_sigsegv(self, logger=LOG)
            except Exception:
                LOG.exception("MG99 CALL | native81 telemetry failed")

    VoiceProcessDriver._watch_exit = classify_native_exit
    VoiceProcessDriver.silence = dead_worker_safe_silence
    Screen._play_with_profile = stabilized_play
    Screen._monitor_live = monitor_after_native_cancellation
    VoiceProcessDriver._mg99_guard = True
    LOG.info('MG99 CALL | installed | dead_worker_cleanup=guarded | orphan_cancel_recovery=1 | adaptive_opt_in=%s',
             os.getenv('MG99_SCREEN_ADAPTIVE', '0'))
