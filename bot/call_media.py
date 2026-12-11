"""Bounded, local-only FFmpeg pipeline for the pinned PyTgCalls raw stream API."""
from __future__ import annotations

import asyncio
import json
import math
import shlex
from pathlib import Path
from .av_quality_v62856 import scaling_filter

FORMATS = 'mov,matroska,webm,ogg,mp3,aac,flac,wav,mpegts,avi,flv'
RESOLUTIONS = {'quality': (1280, 720), 'balanced': (854, 480), 'stable': (640, 360)}


def local_media(path, root):
    # BEHANC_SCREEN82: permit only a read-only movie from the operator's
    # configured local library, in addition to the original data directory.
    from .screen_long_v62882 import valid_movie
    original = Path(path)
    path, root = original.resolve(strict=True), Path(root).resolve(strict=True)
    if path.is_relative_to(root) and path.is_file() and path.stat().st_size:
        return path
    if valid_movie(original):
        return path
    raise ValueError('Call media must be in the data directory or approved movie library.')


async def probe_media(path):
    proc = await asyncio.create_subprocess_exec('ffprobe', '-v', 'error',
        '-protocol_whitelist', 'file,pipe', '-format_whitelist', FORMATS,
        '-show_entries', 'stream=codec_type,codec_name,width,height,avg_frame_rate,pix_fmt,sample_aspect_ratio,bit_rate:stream_side_data=rotation:stream_tags=rotate:format=duration,format_name,bit_rate',
        '-of', 'json', str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        raw, _ = await asyncio.wait_for(proc.communicate(), 20)
        if proc.returncode or len(raw) > 65536:
            raise ValueError('FFprobe rejected the local media container.')
        return json.loads(raw)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def video_dimensions(probe, profile='quality', fps=30):
    if profile not in RESOLUTIONS:
        raise ValueError('Unknown video quality profile.')
    video = next((s for s in probe.get('streams', []) if s.get('codec_type') == 'video'), {})
    width, height = int(video.get('width') or 0), int(video.get('height') or 0)
    if not 2 <= width <= 8192 or not 2 <= height <= 8192:
        raise ValueError('Unsupported source dimensions.')
    max_width, max_height = RESOLUTIONS[profile]
    ratio = min(1.0, max_width / width, max_height / height)
    width, height = max(2, int(width * ratio) // 2 * 2), max(2, int(height * ratio) // 2 * 2)
    try:
        numerator, denominator = str(video.get('avg_frame_rate', '30/1')).split('/')
        source_fps = float(numerator) / float(denominator)
    except (ValueError, ZeroDivisionError):
        source_fps = 30
    # Never send more frames than the source has: a 24 fps film duplicated to
    # 30 fps costs the call encoder 25% more CPU and adds nothing visible.
    rate = fps
    if 10 <= source_fps < fps:
        rate = max(15, int(round(source_fps)))
    return width, height, rate


def ffmpeg_commands(path, dimensions=None, *, threads=2, audio_rate=48000,
                    has_audio=True, duration=None, start_seconds=0, source_video=None):
    if not 1 <= threads <= 8:
        raise ValueError('Invalid decoder thread budget.')
    start_seconds = float(start_seconds)
    if not math.isfinite(start_seconds) or not 0 <= start_seconds <= 86400:
        raise ValueError('Invalid playback offset.')
    if duration is not None and start_seconds > 0 and start_seconds >= float(duration):
        raise ValueError('Playback offset exceeds media duration.')
    loopback = isinstance(path, str) and path.startswith('http://127.0.0.1:')
    base = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
        '-protocol_whitelist', 'file,pipe,http,tcp' if loopback else 'file,pipe',
        '-format_whitelist', FORMATS,
        '-threads', str(threads), '-filter_threads', '1', '-filter_complex_threads', '1']
    if start_seconds:
        base.extend(['-ss', str(start_seconds)])
    if loopback:
        # The URL is a manifest-authorized, loopback-only progressive source.
        # MG_SCREEN_CONTINUITY_62731: loopback timeout.
        base.extend(['-seekable', '0', '-rw_timeout', '120000000'])
    base.extend(['-i', str(path)])
    # MG_SCREEN_STABILITY_V6259: audio and video are separate shell inputs.
    # One audio decoding thread avoids contending with the video decoder
    # on 2-core PRoot devices; picture fidelity and FPS are unchanged.
    audio_base = base.copy()
    audio_base[audio_base.index('-threads') + 1] = '1'
    if has_audio:
        audio = audio_base + ['-map', '0:a:0', '-vn', '-sn', '-dn', '-ac', '2', '-ar', str(audio_rate),
                        '-f', 's16le', 'pipe:1']
    else:
        # Native voice streams require PCM even when the public video is silent.
        # Finite silence ends when the clip ends; it cannot run forever.
        if not dimensions or duration is None or not 0 < float(duration) <= 86400:
            raise ValueError('Video without audio requires a finite measured duration.')
        audio = audio_base + ['-f', 'lavfi', '-i', f'anullsrc=r={audio_rate}:cl=stereo',
                        '-map', '1:a:0', '-vn', '-t', str(float(duration) - start_seconds), '-ac', '2',
                        '-ar', str(audio_rate), '-f', 's16le', 'pipe:1']
    # MG40_UNIFIED_AV: Restore native FFmpeg's direct PCM path.
    # The former aresample=async=1000:first_pts=0 introduced timestamp-based
    # padding/dropping in a raw PCM pipe with an independent native clock.
    # Keep 48k stereo s16le and the single audio decoder thread unchanged.
    video = None
    if dimensions:
        width, height, fps = dimensions
        # Preserve the selected FPS and pixel format. Avoid a redundant swscale
        # pass when source frames are already at the exact target resolution and
        # use square pixels. This saves CPU without changing picture quality.
        metadata = source_video if isinstance(source_video, dict) else {}
        side_data = metadata.get('side_data_list') or []
        try:
            rotated = bool(float((metadata.get('tags') or {}).get('rotate') or 0) % 360)
            rotated |= any(bool(float(item.get('rotation') or 0) % 360)
                           for item in side_data)
        except (TypeError, ValueError):
            rotated = True  # Unknown orientation: retain the safe scaler.
        native_geometry = (metadata.get('width') == width and
                           metadata.get('height') == height and
                           metadata.get('sample_aspect_ratio') in ('1:1', None) and
                           not rotated)
        video = base + ['-map', '0:v:0', '-an', '-sn', '-dn']
        # BEHANC_SCREEN85_FILTER_POOL: calibration-selected video-only filter workers.
        # Default remains 1. No audio change; no quality, resolution or FPS change.
        import os as _screen85_os
        _screen85_raw = _screen85_os.environ.get('BEHANC_SCREEN85_FILTER_THREADS', '1')
        _screen85_workers = 2 if _screen85_raw == '2' else 1
        _screen85_at = video.index('-filter_threads') + 1
        video[_screen85_at] = str(_screen85_workers)
        # MG36_VIDEO_FPS_STABILITY: drop/duplicate to target FPS BEFORE pixel scaling.
        # Decode cost remains source-dependent, but unused 60->30 FPS frames no
        # longer traverse the expensive scaler/colorspace-conversion stage.
        _mg36_filters = [f'fps=fps={fps}:round=near']
        if not native_geometry:
            _mg36_filters.extend((scaling_filter(width, height), 'setsar=1'))  # MG56_VIDEO_FIDELITY
        video += ['-vf', ','.join(_mg36_filters)]
        # One CFR conversion, not an output -r second duplication/drop pass.
        # Native PyTgCalls still receives identical WxH/FPS/YUV420 raw frames.
        video += ['-fps_mode', 'passthrough', '-pix_fmt', 'yuv420p',
                  '-f', 'rawvideo', '-flush_packets', '1', 'pipe:1']
    # BEHANC_CONSOLIDATED_1_PCM: video expression remains unchanged.
    from .behanc_consolidated.audio import normalize_pcm
    return normalize_pcm(shlex.join(audio)), shlex.join(video) if video else None


async def verify_video_frames(path, dimensions, *, start_seconds=0, timeout=25):
    """Decode several scaled YUV420 frames before advertising the video as live.

    This validates the local FFmpeg pipeline, not Telegram's remote reception.
    No URLs or shell interpolation are used; the input is already a verified local path.
    """
    width, height, fps = dimensions
    if width < 2 or height < 2 or fps < 1:
        raise ValueError('Invalid video output dimensions.')
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
               '-protocol_whitelist', 'file,pipe', '-format_whitelist', FORMATS,
               '-threads', '2', '-filter_threads', '1']
    if start_seconds:
        command.extend(['-ss', str(float(start_seconds))])
    command.extend(['-i', str(path), '-map', '0:v:0', '-an', '-sn', '-dn',
                    '-vf', f'scale={width}:{height},setsar=1', '-r', str(fps),
                    '-frames:v', '2', '-pix_fmt', 'yuv420p',
                    '-f', 'rawvideo', '-progress', 'pipe:2', '-y', '/dev/null'])
    proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        _, errors = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise ValueError('FFmpeg video decoder timed out before producing frames.') from exc
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    details = errors.decode('utf-8', 'replace')
    frame_counts = [int(line.partition('=')[2].strip()) for line in details.splitlines()
                    if line.startswith('frame=') and line.partition('=')[2].strip().isdigit()]
    if proc.returncode != 0 or not frame_counts or max(frame_counts) < 1:
        error = [line for line in details.splitlines() if line and not line.startswith(('frame=', 'progress=', 'fps=', 'stream_', 'bitrate=', 'total_size=', 'out_time', 'dup_frames=', 'drop_frames=', 'speed='))]
        reason = (error[-1][:220] if error else 'No decoded video frames produced')
        raise ValueError('FFmpeg cannot decode video frames: ' + reason)
    return True


async def verify_audio_samples(path, *, start_seconds=0, timeout=22):
    """Validate the exact 48k stereo PCM shell command before handing it to NTgCalls.

    Runs <= 350ms of decoding; does not fetch new media or change stream quality.
    Never read the whole audio track into memory.
    """
    import shlex
    audio, _ = ffmpeg_commands(path, None, threads=2, audio_rate=48000,
                               has_audio=True, start_seconds=start_seconds)
    args = shlex.split(audio)
    flag = next((i for i in range(len(args)-1) if args[i:i+2] == ['-f', 's16le']), None)
    if flag is None or args[-1] != 'pipe:1':
        raise ValueError('PCM decoder command is malformed.')
    args[flag:flag] = ['-t', '0.35']
    p = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        # Raw 48k, 2ch, 16-bit = 192k bytes/s; 350ms is ~67k.
        out, err = await asyncio.wait_for(p.communicate(), timeout=timeout)
    except BaseException:
        if p.returncode is None:
            p.kill()
            await p.wait()
        raise
    if p.returncode or len(out) < 3840 or len(out) % 4:
        # Safe bounded diagnostic, no command arguments, source paths or URLs leaked.
        raise ValueError(f'FFmpeg PCM preflight failed (exit={p.returncode}; bytes={len(out)}).')
    return len(out)
