"""Conservative stream and API metrics: measured signals only.

Never present Bot API latency, local decoder cadence, or process counts as
WebRTC RTT / frames delivered to a remote Telegram subscriber.
"""
from collections import deque
from dataclasses import dataclass, field
import math
import statistics


@dataclass
class LatencyWindow:
    capacity: int = 48
    samples: deque = field(default_factory=lambda: deque(maxlen=48))
    failures: int = 0

    def add(self, milliseconds):
        value = float(milliseconds)
        if not math.isfinite(value) or value < 0:
            raise ValueError('Latency must be finite and non-negative.')
        self.samples.append(value)

    def failure(self):
        self.failures += 1

    def report(self):
        values = list(self.samples)
        if not values:
            return {'last': None, 'median': None, 'p95': None, 'jitter': None,
                    'samples': 0, 'failed': self.failures}
        ordered = sorted(values)
        # Empirical nearest-rank quantile; no invented population estimate.
        p95 = ordered[max(0, math.ceil(.95 * len(ordered)) - 1)]
        jitter = (statistics.mean(abs(a-b) for a, b in zip(values, values[1:]))
                  if len(values) > 1 else None)
        return {'last': round(values[-1], 1), 'median': round(statistics.median(values), 1),
                'p95': round(p95, 1), 'jitter': round(jitter, 1) if jitter is not None else None,
                'samples': len(values), 'failed': self.failures}


@dataclass
class VideoTrackWatchdog:
    """Report only a directly observed audio/video decoder mismatch.

    When the process tree is opaque (PRoot/native code), missing video telemetry
    is an UNKNOWN condition, never evidence of failed remote playback.
    """
    consecutive: int = 0
    attempts: int = 0
    next_retry_at: float = 0.0
    threshold: int = 4
    max_attempts: int = 1

    def observe(self, resources, now, *, playing, elapsed):
        if not playing or elapsed < 15 or not isinstance(resources, dict):
            self.consecutive = 0
            return False
        # Require affirmative evidence that the media engine is emitting audio.
        if not (resources.get('ffmpeg_processes', 0) and
                resources.get('ffmpeg_audio_observed') is True):
            self.consecutive = 0
            return False
        if resources.get('ffmpeg_video_observed') is not False:
            self.consecutive = 0
            return False
        self.consecutive += 1
        if (self.consecutive >= self.threshold and
                self.attempts < self.max_attempts and now >= self.next_retry_at):
            self.attempts += 1
            self.consecutive = 0
            self.next_retry_at = now + 90
            return True
        return False
