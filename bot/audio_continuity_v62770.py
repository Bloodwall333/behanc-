"""BEHANC MG70: evidence-based audio liveness and local PCM bridge selection.

No Telegram calls, native session restart or video quality modification is made here.
Telemetry is observational and may be absent in PRoot. Missing telemetry never
triggers a speculative recovery. Never log local paths or credentials.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import shlex
import sys
import time


def local_pcm_bridge_command(command: str, *, path, duration, offset=0, has_audio=True):
    """Wrap local finite PCM decoder; progressive/unknown sources remain native.

    Failure to verify eligibility safely returns the exact old command.
    """
    if os.environ.get('MG70_PCM_BRIDGE', '1').strip() == '0' or not has_audio:
        return command
    try:
        duration, offset = float(duration), float(offset)
        if not all(math.isfinite(x) for x in (duration, offset)):
            return command
        if not 0 <= offset < duration <= 86400:
            return command
        source = Path(path)
        if not source.is_absolute() or not source.is_file() or source.stat().st_size <= 0:
            return command
        parts = shlex.split(command)
        if not parts or os.path.basename(parts[0]) != 'ffmpeg':
            return command
        if parts[-1] != 'pipe:1' or any(x not in parts for x in ('-f', 's16le', '-ac', '2', '-ar', '48000')):
            return command
        positions = [n for n,t in enumerate(parts) if t == '-i']
        if len(positions) != 1 or positions[0]+1 >= len(parts) or Path(parts[positions[0]+1]) != source:
            return command
        return shlex.join([sys.executable, '-u', '-m', 'bot.audio_bridge_v62737',
                           '--duration', str(duration), '--offset', str(offset), '--', *parts])
    except (OSError, TypeError, ValueError):
        return command


class AudioOnlyGuard:
    """Conservative audio-only decoder watchdog based on fresh /proc samples.

    Requires an audio stream that demonstrably produced bytes before raising
    an alarm. Never claims to know what remote listeners actually heard.
    """
    def __init__(self, *, grace=16.0, stall=19.0):
        self.grace = grace
        self.stall = stall
        self.reset()

    def reset(self, now=None):
        self.started = time.monotonic() if now is None else float(now)
        self.sample_at = None
        self.last_bytes = None
        self.progress_seen = False
        self.last_progress = self.started
        self.missing_since = None
        self.samples = 0

    def check(self, telemetry, *, now=None, playing=True, remaining=None):
        now = time.monotonic() if now is None else float(now)
        if not playing or (remaining is not None and remaining < 25):
            self.reset(now)
            return None
        if now-self.started < self.grace or not isinstance(telemetry, dict):
            return None
        stamp = telemetry.get('telemetry_sample_time')
        if type(stamp) not in (int,float) or (self.sample_at is not None and stamp <= self.sample_at):
            return None
        if now-stamp > 30 or stamp < self.started:
            return None
        self.sample_at = stamp
        if telemetry.get('video_probe_supported') is not True:
            return None
        if telemetry.get('ffmpeg_video_observed') is True:
            return None
        observed = telemetry.get('ffmpeg_audio_observed')
        value = telemetry.get('ffmpeg_audio_output_bytes')
        self.samples += 1
        if observed is True and type(value) is int and value >= 0:
            self.missing_since = None
            if self.last_bytes is None or value != self.last_bytes:
                # Byte counters may reset after an FFmpeg process replaces itself.
                self.progress_seen = self.progress_seen or (self.last_bytes is not None and value > self.last_bytes)
                self.last_bytes = value
                self.last_progress = now
                return None
            if (self.progress_seen and self.samples >= 3
                    and now-self.last_progress >= self.stall):
                return 'audio_output_stalled'
            return None
        if observed is False and self.progress_seen and telemetry.get('ffmpeg_processes', 0) >= 0:
            if self.missing_since is None:
                self.missing_since = now
            elif now-self.missing_since >= self.stall:
                return 'audio_decoder_missing'
        else:
            self.missing_since = None
        return None
