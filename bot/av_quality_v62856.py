"""AV56: safe PCM preflight and native microphone unmute for the pinned call worker.

Local-only inspection. Audio output is never copied to logs or persistent files.
This module does NOT claim that PCM decoded locally was received by Telegram.
"""
from __future__ import annotations

import asyncio
from array import array
import math
import os
from pathlib import Path
import shlex
import sys
import time

RATE = 48000
CHANNELS = 2
SAMPLE_BYTES = 2
PREVIEW_SECONDS = 0.26
MAX_PCM = 96000  # bounded, >0.26s stereo PCM 48k


class AudioDecodeFailed(ValueError):
    pass


def short_pcm_command(command: str) -> list[str]:
    """Constrain the existing FFmpeg command to a short output, with no shell."""
    args = shlex.split(command)
    if not args or Path(args[0]).name != 'ffmpeg':
        raise AudioDecodeFailed('Unexpected PCM decoder executable')
    if not any(args[i:i+2] == ['-f', 's16le'] for i in range(len(args) - 1)):
        raise AudioDecodeFailed('Expected signed 16-bit PCM output')
    if args[-1] != 'pipe:1' or args.count('-i') != 1:
        raise AudioDecodeFailed('Unexpected PCM command layout')
    ix = next(i for i in range(len(args) - 1) if args[i:i+2] == ['-f', 's16le'])
    args[ix:ix] = ['-t', str(PREVIEW_SECONDS)]
    return args


async def verify_audio_pcm(command: str, *, has_audio: bool, source_path=None,
                           cache=None, timeout=7.0, remaining=None):
    """Verify an audio source is decodable before replacing the active call.

    Silent introductions are valid and never blocked. No network replay and no
    remote progressive probe. Caches ONLY immutable identities of local media.
    """
    if not has_audio:
        return {'status': 'no_audio_in_source', 'samples': 0}
    if isinstance(source_path, str) and source_path.startswith('http://127.0.0.1:'):
        return {'status': 'progressive_skipped', 'samples': 0}
    if remaining is not None and 0 <= float(remaining) < 0.25:
        return {'status': 'near_end_skipped', 'samples': 0}
    key = None
    if source_path is not None:
        try:
            path = Path(source_path)
            stat = path.stat()
            if path.is_file():
                key = (str(path.resolve()), stat.st_size, stat.st_mtime_ns)
                if cache is not None and key in cache:
                    return {'status': 'cached_ok', 'samples': cache[key]}
        except (OSError, TypeError, ValueError):
            pass
    args = short_pcm_command(command)
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except FileNotFoundError as exc:
        raise AudioDecodeFailed('FFmpeg executable unavailable') from exc
    try:
        raw, error = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            proc.kill()
        await proc.communicate()
        raise
    if proc.returncode != 0:
        # Do not include FFmpeg stderr, which may contain private media paths.
        raise AudioDecodeFailed(f'PCM decoder failed (returncode={proc.returncode})')
    if len(raw) > MAX_PCM or len(raw) % (CHANNELS * SAMPLE_BYTES) != 0 or len(raw) < 3840:
        raise AudioDecodeFailed('PCM decoder returned an invalid or empty audio buffer')
    samples = len(raw) // (CHANNELS * SAMPLE_BYTES)
    pcm = array('h')
    pcm.frombytes(raw)
    if sys.byteorder != 'little':
        pcm.byteswap()
    peak = max((abs(x) for x in pcm), default=0)
    energy = sum(int(x) * int(x) for x in pcm)
    rms = math.sqrt(energy / max(len(pcm), 1))
    report = {'status': 'decoded_ok', 'samples': samples, 'peak': peak,
              'rms_dbfs': round(20 * math.log10(rms / 32768), 1) if rms else None,
              'elapsed_ms': round((time.monotonic()-started) * 1000)}
    if cache is not None and key is not None:
        if len(cache) > 16:
            cache.clear()
        cache[key] = samples
    return report


async def unmute_native_audio(calls, cid, *, timeout=3.0):
    """Unmute this call's outgoing microphone track after source replacement.

    Does not retry calls.play(), join again, or affect an existing video track.
    """
    fn = getattr(calls, 'unmute', None)
    if not callable(fn):
        return 'api_unavailable'
    try:
        outcome = await asyncio.wait_for(fn(cid), timeout=timeout)
    except asyncio.TimeoutError:
        return 'timeout'
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # No exception text; it could contain peer/session identifiers.
        return 'error_' + type(exc).__name__[:64]
    return 'accepted' if outcome is not False else 'rejected'


def scaling_filter(width: int, height: int):
    """Fidelity-biased scaler, with a bounded CPU alternative for PRoot."""
    preference = os.getenv('MG56_VIDEO_SCALER', 'adaptive').strip().lower()
    if preference not in {'adaptive', 'bilinear', 'bicubic'}:
        preference = 'adaptive'
    if preference == 'adaptive':
        # Bicubic gives crisper downscaling at HD where an extra scaler pass is
        # tolerable. On constrained systems, preserve the original bilinear cost.
        cores = os.cpu_count() or 2
        try:
            cores = min(cores, len(os.sched_getaffinity(0)))
        except (AttributeError, OSError):
            pass
        # Respect an explicit cgroup CPU quota when exposed through PRoot.
        try:
            quota, period = Path('/sys/fs/cgroup/cpu.max').read_text().split()[:2]
            if quota != 'max':
                cores = min(cores, float(quota) / float(period))
        except (OSError, ValueError, ZeroDivisionError):
            pass
        preference = 'bicubic' if cores >= 4 and width >= 960 and height >= 540 else 'bilinear'
    return f'scale={width}:{height}:flags={preference}'
