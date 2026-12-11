"""Passive FFmpeg audio decoder telemetry watchdog for BEHANC.

No new MTProto client, audio recording, audio player, network probe, or video
pipeline.  Runs only inside Music's existing async tick and never acts unless
an actual decoder was observed and subsequently disappeared.
"""
from __future__ import annotations

import logging
import os
import time

LOG = logging.getLogger('media_guard.mg115.audio')


def _float_env(name: str, default: float, low: float, high: float) -> float:
    try:
        return max(low, min(high, float(os.environ.get(name, default))))
    except (TypeError, ValueError, OverflowError):
        return default


class DecoderHealth:
    """Identify a missing audio decoder from already-emitted worker heartbeats.

    A stale heartbeat or an unobservable /proc tree is never proof of failure.
    Silence in the destination's speaker while decoder is alive is undetectable.
    """
    def __init__(self):
        self.enabled = os.getenv('MG115_AUDIO_MONITOR', '1').strip().lower() not in {'0', 'false', 'no', 'off'}
        self.loss_seconds = _float_env('MG115_DECODER_LOSS_SECONDS', 10, 8, 30)
        self.start_grace = _float_env('MG115_AUDIO_START_GRACE', 18, 12, 60)
        self.cooldown = _float_env('MG115_DECODER_COOLDOWN', 25, 15, 120)
        self.reset()

    def reset(self):
        self.track = None
        self.started = 0.0
        self.last_good = None
        self.warned = False
        self.last_attempt = 0.0
        self.worker_generation = None

    def recovered(self, track):
        # The previous FFmpeg has been replaced; require a fresh observed decoder
        # before treating any future negative /proc samples as genuine losses.
        self.track = track
        self.started = time.monotonic()
        self.last_good = None
        self.warned = False
        self.last_attempt = self.started
        LOG.info('MG115 AUDIO | decoder_watch_rearmed | fresh_positive_required=1')

    def inspect(self, music):
        if not self.enabled:
            return False
        if (getattr(music, 'current', None) is None or getattr(music, 'state', None) != 'playing'
                or getattr(music, '_request_skip', False)):
            self.reset()
            return False
        now = time.monotonic()
        if self.track is not music.current:
            self.reset()
            self.track = music.current
            self.started = now
            return False
        if (getattr(music, '_audio_resume_pending', False) or (getattr(music, '_audio_recover_task', None)
                and not music._audio_recover_task.done())):
            return False
        voice = getattr(music.s, 'voice', None)
        driver = getattr(voice, 'driver', None)
        if (not voice or not driver or not voice.connected or not driver.connected
                or getattr(driver, '_media_kind', None) != 'play_audio'):
            return False
        last_beat = getattr(driver, '_last_beat', 0)
        if not isinstance(last_beat, (int, float)) or now-last_beat > 6.5:
            return False
        generation = getattr(driver, '_generation', None)
        if self.worker_generation is None:
            self.worker_generation = generation
        elif generation != self.worker_generation:
            self.worker_generation = generation
            self.last_good = None
            self.started = now
            return False
        resources = getattr(driver, 'telemetry', None)
        if not isinstance(resources, dict) or type(resources.get('ffmpeg_audio_observed')) is not bool:
            return False
        stream = resources.get('stream')
        if not isinstance(stream, dict) or stream.get('kind') != 'play_audio':
            return False
        if resources['ffmpeg_audio_observed']:
            self.last_good = now
            self.warned = False
            return False
        # Never speculate about a missing decoder unless it was positively
        # visible earlier in the same track and worker generation.
        if self.last_good is None or now-self.started < self.start_grace:
            return False
        if now-self.last_good < self.loss_seconds or now-self.last_attempt < self.cooldown:
            return False
        try:
            remaining = music._play_duration(music.current) - music._elapsed()
        except (AttributeError, TypeError, ValueError):
            return False
        if remaining < 20 or music._audio_recover_attempts >= music._audio_recover_limit:
            return False
        self.last_attempt = now
        self.warned = True
        # Freeze at the last positive decoder heartbeat to avoid seeking past
        # the segment that became silent before watchdog confirmation.
        continuity = getattr(music, '_mg113', None)
        if continuity is not None:
            continuity.stall()
            if continuity.stall_at is not None:
                continuity.stall_at = min(continuity.stall_at, self.last_good)
        music._audio_resume_pending = True
        music._audio_recover_after = now + 0.2
        LOG.warning('MG115 AUDIO | decoder_disappeared | gap_s=%.1f | remaining_s=%.1f | action=resume_local_file',
                    now-self.last_good, remaining)
        return True
