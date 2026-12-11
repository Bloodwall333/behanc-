"""MG40: observe fresh PCM only; stale PRoot counters never trigger replay."""
from __future__ import annotations
import logging
import math
import time

LOG = logging.getLogger('media_guard.music.continuity40')


def _reset(music):
    music._mg34_audio_sample = None
    music._mg34_missing_since = 0.0
    music._mg34_stall_since = 0.0


def observe(music, now=None):
    now = time.monotonic() if now is None else now
    identity = (id(music.current), music._started)
    if getattr(music, '_mg40_observed_track', None) != identity:
        _reset(music)
        music._mg40_observed_track = identity
    owner = getattr(music.s, 'call_owner', None)
    screen = getattr(music.s, 'screen', None)
    if (not music.current or music.state != 'playing' or music._request_skip
        or music._audio_recover_attempts >= music._audio_recover_limit
        or music._audio_resume_pending or (screen is not None and screen.busy)
        or (owner is not None and owner.owner not in (None, 'music'))):
        _reset(music)
        return 'inactive'
    if now-music._started < 18 or now < music._audio_recover_after:
        _reset(music)
        return 'warmup'
    if music._play_duration(music.current)-music._elapsed() <= 10:
        _reset(music)
        return 'natural_end'
    driver = getattr(music.s.voice, 'driver', None)
    if not music._audio_file or not music.s.voice.connected or not driver or not driver.connected:
        _reset(music)
        return 'not_ready'
    try:
        diag = driver.diagnostics()
        resources = diag.get('resources') or {}
    except Exception:
        _reset(music)
        return 'unmeasurable'
    if not isinstance(diag, dict) or not isinstance(resources, dict):
        _reset(music)
        return 'unmeasurable'
    if not diag.get('alive') or not diag.get('connected') or diag.get('media_kind') != 'play_audio':
        _reset(music)
        return 'different_media'
    stamp = resources.get('telemetry_sample_time')
    count = resources.get('ffmpeg_audio_output_bytes')
    if (type(stamp) not in (int, float) or not math.isfinite(stamp)
        or stamp < music._started or not 0 <= now-stamp <= 15
        or resources.get('video_probe_supported') is not True
        or resources.get('ffmpeg_audio_observed') is not True
        or type(count) is not int or count < 0):
        _reset(music)
        return 'unmeasurable'
    old = music._mg34_audio_sample
    if old and stamp <= old[0]:
        return 'same_telemetry'
    if old and (stamp-old[0] > 15 or count < old[1]):
        _reset(music)
        old = None
    music._mg34_audio_sample = (stamp, count)
    if not old or count > old[1]:
        music._mg34_stall_since = 0
        return 'flowing'
    if not music._mg34_stall_since:
        music._mg34_stall_since = now
    if now-music._mg34_stall_since < 25:
        return 'suspect_stall'
    # PROC statistics alone cannot prove audible silence in PRoot. Preserve the
    # existing native EOF/reconnect recovery, its one-replay budget and offset.
    LOG.warning('MG40 audio | fresh_pcm_stall | native_eof_required=1 | replay=0')
    _reset(music)
    return 'stall_observed'
