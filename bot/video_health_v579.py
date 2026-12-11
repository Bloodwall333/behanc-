"""Conservative, generation-scoped video-pipe health policy.

Counts written by FFmpeg reflect local progress only, not receipt by Telegram.
No remote-control, network probes or quality/fps changes are performed here.
"""
from __future__ import annotations

import time


class VideoFlowGuard:
    """Only raise an alarm from repeatable *positive* local procfs evidence.

    Procfs is frequently restricted inside PRoot: absence of reliable process
    information must not cause a restart. Audio without a video child is valid
    for songs but only ever evaluated for explicitly active screen video.
    """

    def __init__(self, *, start=None, grace=16.0, stall=22.0):
        self.started = time.monotonic() if start is None else float(start)
        self.grace = max(8.0, float(grace))
        self.stall = max(12.0, float(stall))
        self.last_progress = self.started
        self.last_bytes = None
        self.audio_visible_since = None
        self.video_ever_seen = False
        self.samples = 0
        self.last_sample = None

    def check(self, resources, *, now=None, paused=False, remaining=None):
        """Return a diagnostic reason only after a sustained local video fault.

        Unsupported /proc/IO reads return None and disable progress diagnosis.
        Near end-of-file, expected decoder termination must never be alarmed.
        """
        now = time.monotonic() if now is None else float(now)
        if paused or (remaining is not None and remaining < 26):
            self.last_progress = now
            self.audio_visible_since = None
            self.last_bytes = None
            return None
        if not isinstance(resources, dict) or resources.get('video_probe_supported') is not True:
            return None
        if now - self.started < self.grace:
            return None
        # One cached heartbeat must not be counted as many new FFmpeg samples.
        stamp = resources.get('telemetry_sample_time')
        if isinstance(stamp, (int, float)):
            if now - stamp > 30 or stamp <= (self.last_sample or 0):
                return None
            self.last_sample = stamp
        video = resources.get('ffmpeg_video_observed')
        audio = resources.get('ffmpeg_audio_observed')
        if video is True:
            self.video_ever_seen = True
            self.audio_visible_since = None
        elif audio is True:
            if self.audio_visible_since is None:
                self.audio_visible_since = now
            if now - self.audio_visible_since >= self.stall:
                return 'video_process_absent_audio_present'
        else:
            self.audio_visible_since = None
            # Neither track is confirmed; the stream may be ending, or procfs
            # may be temporarily incomplete. Never recycle solely on this.
            return None
        if video is not True:
            return None
        count = resources.get('ffmpeg_video_output_bytes')
        if type(count) is not int or count < 0:
            # Video is visible but IO counters cannot be trusted in this PRoot.
            self.last_bytes = None
            self.last_progress = now
            return None
        if self.last_bytes is None or count != self.last_bytes:
            self.last_bytes = count
            self.last_progress = now
            self.samples += 1
            return None
        self.samples += 1
        if self.samples >= 3 and now - self.last_progress >= self.stall:
            return 'video_process_output_stalled'
        return None
