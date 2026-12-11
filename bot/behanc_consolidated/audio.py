"""Deterministic direct PCM and bounded recovery from typed native audio EOF."""
from __future__ import annotations

import logging
import math
from pathlib import Path
import shlex
import time

LOG = logging.getLogger('behanc.audio')


def normalize_pcm(command):
    """Keep the selected input/video intact; remove the known Python PCM hop.

    No pacing thread, sound amplitude heuristic, mute/unmute or extra call.
    The native reader controls consumption of the direct 48 kHz stereo pipe.
    """
    if not isinstance(command, str):
        raise ValueError('PCM command must be text')
    args = shlex.split(command)
    if any(x == 'bot.audio_bridge_v62737' for x in args) and '--' in args:
        args = args[args.index('--') + 1:]
    if not args or Path(args[0]).name != 'ffmpeg':
        raise ValueError('Unknown PCM backend; original installation preserved')
    pairs = list(zip(args, args[1:]))
    if args[-1] != 'pipe:1' or ('-f', 's16le') not in pairs:
        raise ValueError('Native raw PCM output required')
    if ('-ar', '48000') not in pairs or ('-ac', '2') not in pairs:
        raise ValueError('48 kHz stereo output required')
    # Generated silence for a source without audio stays finite and unchanged.
    if any('anullsrc=' in a for a in args):
        return shlex.join(args)
    if '-i' not in args or '-map' not in args:
        raise ValueError('Unknown FFmpeg PCM input')
    at = args.index('-threads') if '-threads' in args else -1
    if at >= 0 and at < args.index('-i'):
        args[at + 1] = '1'
    for option in ('-af', '-filter:a'):
        if option in args:
            at = args.index(option) + 1
            filters = args[at].split(',')
            # Preserve volume, equalization and other user filters. Consolidate
            # only resampling/timestamp stages already owned by call_media.
            filters = [f for f in filters if not f.startswith(('aresample=', 'asetpts='))]
            filters.extend(('aresample=48000:async=1:first_pts=0', 'asetpts=N/SR/TB'))
            args[at] = ','.join(filters)
            break
    else:
        at = next(i for i in range(len(args) - 1) if args[i:i+2] == ['-f', 's16le'])
        args[at:at] = ['-af', 'aresample=48000:async=1:first_pts=0,asetpts=N/SR/TB']
    if '-flush_packets' not in args:
        args[-1:-1] = ['-flush_packets', '1']
    return shlex.join(args)


async def recover_audio(screen, driver, *, remaining, now=None):
    """Recover a confirmed microphone EOF, never an indirect /proc estimate.

    Uses the existing seek-aware A/V recovery and its original shared budget.
    A manual pause, disconnected worker, stale event or short remainder cannot
    trigger recovery. It never claims to detect what a remote listener hears.
    """
    now = time.monotonic() if now is None else float(now)
    if driver is None:
        return False
    key = (getattr(screen, '_playlist_index', None), str(getattr(screen, '_current_file', '')),
           getattr(screen, '_title', ''))
    state = getattr(screen, '_behanc_audio_state', None)
    started = float(getattr(screen, '_started', now) or now)
    seq = getattr(driver, 'audio_fault_seq', 0)
    if type(seq) is not int or seq < 0:
        return False
    # At a new item, consume prior source events rather than treating them as
    # faults of the replacement. A new startup time re-arms freshness only.
    if state is None or state['key'] != key or started < state['started']:
        screen._behanc_audio_state = {'key': key, 'seq': seq, 'repairs': 0,
                                     'last': 0.0, 'started': started}
        return False
    previous = state['seq']
    state['seq'] = seq
    if seq <= previous:
        return False
    fault_at = float(getattr(driver, 'audio_fault_at', 0) or 0)
    if (not math.isfinite(float(remaining)) or remaining <= 25
            or now - started < 6 or not 0 <= now - fault_at <= 12
            or fault_at < started + 4
            or getattr(screen, '_paused', False) or getattr(screen, '_next_requested', False)
            or getattr(screen, '_state', '') != 'live'
            or getattr(screen, '_current_kind', '') != 'video'
            or getattr(driver, '_media_kind', '') != 'play_video'
            or not getattr(driver, 'alive', True)
            or not bool(getattr(getattr(screen.s, 'voice', None), 'connected', False))):
        return False
    if state['repairs'] >= 2 or (state['repairs'] and now - state['last'] < 45):
        LOG.warning('Audio EOF persisted; bounded recovery budget preserved')
        return False
    if getattr(screen, '_recoveries', 0) >= getattr(screen, '_recovery_limit', 0):
        return False
    state['repairs'] += 1
    state['last'] = now
    LOG.warning('Confirmed native audio EOF; recovering current A/V at its position')
    await screen._regenerate_video('confirmed_audio_eof')
    state['started'] = float(getattr(screen, '_started', now) or now)
    state['seq'] = getattr(driver, 'audio_fault_seq', seq)
    return True
