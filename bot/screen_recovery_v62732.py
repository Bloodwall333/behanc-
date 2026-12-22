"""MG32 bounded video/audio continuity controller for the Media Guard /screen.

This module does not touch bitrate, resolution, FPS or MTProto credentials.
It restores the SAME media with the SAME profile, and does not claim to prove
that remote Telegram subscribers received the frame data.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

LOG = logging.getLogger('media_guard.screen.continuity32')
MARK = 'MG32 SCREEN'


def install(Screen):
    if getattr(Screen, '_mg32_installed', False):
        return
    if not all(hasattr(Screen, a) for a in ('_monitor_live', '_regenerate_video', 'next_item', '_play_with_profile')):
        raise RuntimeError('MG32: unexpected screen class')
    original_monitor = Screen._monitor_live
    original_regenerate = Screen._regenerate_video
    original_next = Screen.next_item

    def next_item(self, *args, **kwargs):
        self._mg32_next_generation = getattr(self, '_mg32_next_generation', 0) + 1
        return original_next(self, *args, **kwargs)

    def eligible(self, playback_limit, next_generation):
        if self._state not in ('live', 'recovering'):
            return False
        if self._paused or self._next_requested:
            return False
        if getattr(self, '_mg32_next_generation', 0) != next_generation:
            return False
        if getattr(self, '_playlist_deadline', 0) and time.monotonic() >= self._playlist_deadline:
            return False
        if not self._current_file or self._current_kind not in ('video', 'photo'):
            return False
        return (playback_limit - self.position()) > 9.0

    async def regenerate(self, reason):
        # Previous MG31 implementations can already replay a progressive URL;
        # preserve their own safety checks when possible.
        if self._current_progressive is None:
            LOG.warning('%s | replay_local | reason=%s | attempt=%s/%s',
                        MARK, reason, self._recoveries + 1, self._recovery_limit)
            return await original_regenerate(self, reason)
        from .link_media import LinkMediaError
        session = self._current_progressive.session
        if session.error:
            raise LinkMediaError('Progressive video source failed; cannot safely reconstruct missing bytes.')
        if self._recoveries >= self._recovery_limit:
            raise LinkMediaError('Progressive video exhausted its bounded recovery attempts.')
        source = self._current_file
        if session.finished:
            file = Path(session.file)
            if not file.is_file() or file.stat().st_size <= 0:
                raise LinkMediaError('Progressive media file disappeared.')
            source = file
        self._recoveries += 1
        self._last_video_alarm = reason
        self._state = 'recovering'
        position = self.position()
        if self._duration:
            position = min(position, max(0.0, self._duration - 2.0))
        LOG.warning('%s | replay_progressive | reason=%s | offset=%.1fs | attempt=%d',
                    MARK, reason, position, self._recoveries)
        driver = self.s.voice.driver
        if self._recoveries > 1 and hasattr(driver, 'recycle_video'):
            await driver.recycle_video('mg32_progressive_recovery')
        # A seek over an active localhost spool must decode through previous
        # frames, whereas a completely downloaded file is seekable.
        await self._play_with_profile(source, start_seconds=position)
        self._current_file = source
        self._offset = position
        self._started = time.monotonic()
        self._end_epoch = getattr(driver, 'stream_epoch', 0)
        self._paused = False
        from .screen import VideoFlowGuard
        self._video_guard = VideoFlowGuard(start=self._started)
        self._state = 'live'
        await self._edit_live()

    async def monitor(self, playback_limit):
        from .link_media import LinkMediaError
        skip_generation = getattr(self, '_mg32_next_generation', 0)
        self._mg32_stall_warnings = 0
        while True:
            try:
                result = await original_monitor(self, playback_limit)
            except asyncio.CancelledError:
                raise
            except LinkMediaError as exc:
                reason = str(exc).lower()
                if 'progressive transfer stalled' in reason:
                    session = getattr(self._current_progressive, 'session', None)
                    if session is None or session.error or self._mg32_stall_warnings >= 2:
                        raise
                    self._mg32_stall_warnings += 1
                    LOG.warning('%s | progressive_stalled | warning=%d | preserved=1 | downloaded=%s',
                                MARK, self._mg32_stall_warnings, getattr(session, 'size', None))
                    # The original 50/90s guard must not take down an otherwise
                    # healthy native video pipe; its own FFmpeg watchdog still
                    # monitors video output. Do not mask source errors forever.
                    session.last_progress = time.monotonic()
                    continue
                if 'call engine disconnected' not in reason:
                    raise
                LOG.warning('%s | disconnected | grace=6s', MARK)
                for _ in range(12):
                    if not eligible(self, playback_limit, skip_generation):
                        return
                    if self.s.voice.connected:
                        LOG.info('%s | connection_restored | video_preserved=1', MARK)
                        break
                    await asyncio.sleep(0.5)
                else:
                    driver = getattr(self.s.voice, 'driver', None)
                    if driver is None:
                        raise
                    if getattr(self, '_recoveries', 0) >= self._recovery_limit:
                        raise
                    if not getattr(driver, 'alive', False):
                        # Honor RestartBudget: never bypass native crash/flood
                        # cooldown, but permit a fresh worker when allowed.
                        budget = getattr(driver, 'budget', None)
                        if budget is None or budget.wait:
                            raise
                        LOG.warning('%s | worker_restart | budget_ok=1', MARK)
                        await self._regenerate_video('native_worker_restart')
                        continue
                    LOG.warning('%s | reconnect_native | rebuilding_video_and_audio=1', MARK)
                    # A disconnected native session cannot be repaired merely
                    # by reconnecting the Bot API. Regenerate the native call
                    # generation, then restore the full video Stream.
                    if not hasattr(driver, 'recycle_video'):
                        raise
                    # play_video joins again by itself. The worker is healthy, and
                    # restarting it takes over a minute on the tablet, so that is
                    # left to the second attempt (Screen recovery recycles it).
                    try:
                        await self._regenerate_video('native_disconnect')
                    except (asyncio.CancelledError, LinkMediaError):
                        raise
                    except Exception as error:
                        if self._recoveries >= self._recovery_limit:
                            raise
                        LOG.warning('%s | rejoin_failed=%s', MARK, type(error).__name__)
                    continue
                # Reconnected during the grace period. Continue monitoring
                # rather than invoking silence or seeking unnecessarily.
                continue
            else:
                if not eligible(self, playback_limit, skip_generation):
                    return result
                if getattr(self, '_recoveries', 0) >= self._recovery_limit:
                    raise LinkMediaError('The video ended early after all safe recovery attempts.')
                LOG.warning('%s | unexpected_monitor_return | remaining=%.1fs',
                            MARK, playback_limit - self.position())
                await self._regenerate_video('unexpected_video_end')
                continue

    Screen.next_item = next_item
    Screen._regenerate_video = regenerate
    Screen._monitor_live = monitor
    Screen._mg32_installed = True
    LOG.info('%s | INSTALLED | reconnect_grace=6s | bounded_replay=1 | quality_preserved=1', MARK)
