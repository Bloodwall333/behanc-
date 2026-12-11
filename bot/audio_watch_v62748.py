"""PCM output liveness observer for active voice playback (v6.27.48).

Only native voice-worker /proc telemetry is used. A decoder gap is signaled
only after audio output or a live audio decoder was seen and then vanished.
Unreadable, old and non-monotonic PRoot process counters never start recovery.
This cannot measure what Telegram call participants actually hear.
"""
from __future__ import annotations
import time


class PCMFlowWatch:
    def __init__(self, *, grace=17.0, stall=23.0):
        self.grace, self.stall = float(grace), float(stall)
        self.reset()

    def reset(self, *, now=None):
        self.started = time.monotonic() if now is None else float(now)
        self.previous_sample = None
        self.last_bytes = None
        self.last_progress = self.started
        self.ever_active = False
        self.seen_decoder = False
        self.decoder_missing_since = None

    def check(self, telemetry, *, now=None, paused=False, remaining=None):
        now = time.monotonic() if now is None else float(now)
        if paused or (remaining is not None and remaining <= 30):
            self.last_progress = now
            self.decoder_missing_since = None
            return None
        if not isinstance(telemetry, dict) or now-self.started < self.grace:
            return None
        stamp = telemetry.get('telemetry_sample_time')
        if type(stamp) not in (float, int) or stamp <= 0 or now-stamp > 19 or stamp > now+2:
            return None
        if self.previous_sample == stamp:
            return None
        self.previous_sample = stamp
        active = telemetry.get('ffmpeg_audio_observed') is True
        value = telemetry.get('ffmpeg_audio_output_bytes')
        if active:
            self.seen_decoder = True
            self.decoder_missing_since = None
        if type(value) is int and value >= 0 and active:
            if self.last_bytes is None or value != self.last_bytes:
                if self.last_bytes is not None and value > self.last_bytes:
                    self.ever_active = True
                self.last_progress = now
                self.last_bytes = value
                return None
            if self.ever_active and now-self.last_progress >= self.stall:
                return 'native_pcm_stalled'
        elif not active and self.seen_decoder:
            if self.decoder_missing_since is None:
                self.decoder_missing_since = now
            elif now-self.decoder_missing_since >= self.stall:
                return 'native_audio_decoder_disappeared'
        # No /proc support is inconclusive: never force a native call restart.
        return None
