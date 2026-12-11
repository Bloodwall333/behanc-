"""Bounded FFmpeg still-image conversion and screen playback command parsing.

Only local, downloaded images are passed to FFmpeg; URLs are handled by
LinkMedia's network safety layer. Generated clips have finite durations.
"""
from __future__ import annotations

import asyncio
import os
import json
from pathlib import Path


IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}


def photo_duration(value=None):
    """Return a bounded still-picture duration, defaulting to 45 seconds."""
    raw = value if value is not None else os.getenv('SCREEN_PHOTO_SECONDS', '45')
    try:
        seconds = int(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError('Photo duration must be an integer number of seconds (5-300).') from exc
    if not 5 <= seconds <= 300:
        raise ValueError('Photo duration must be between 5 and 300 seconds.')
    return seconds


def parse_timestamp(value: str) -> int:
    """Parse 90, 01:30, or 01:02:03; restrict seeks to 24 hours."""
    fields = (value or '').split(':')
    if not 1 <= len(fields) <= 3 or any(not part.isascii() or not part.isdigit() for part in fields):
        raise ValueError('Use seconds, MM:SS or HH:MM:SS (example: 01:30).')
    if len(fields) > 1 and any(int(p) >= 60 for p in fields[1:]):
        raise ValueError('Minutes and seconds must be below 60.')
    amount = 0
    for part in fields:
        amount = amount * 60 + int(part)
    if amount > 86400:
        raise ValueError('Seek cannot exceed 24 hours.')
    return amount


async def render_photo_clip(image: Path, output: Path, seconds: int, *, timeout=100):
    """Render one image into a small finite silent MP4, avoiding arbitrary shell use.

    Image input was downloaded inside the bounded data directory. The native
    voice worker supplies a PCM silence source during playback. A GIF is shown
    as its first frame. No extra audio or network access is enabled.
    """
    seconds = photo_duration(seconds)
    image, output = Path(image), Path(output)
    if image.suffix.lower() not in IMAGE_EXTENSIONS or not image.is_file() or not image.stat().st_size:
        raise ValueError('Not a supported nonempty picture (JPEG/PNG/WebP/GIF).')
    # Inspect dimensions before decoding potentially hostile giant images.
    inspection = await asyncio.create_subprocess_exec(
        'ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
        '-select_streams', 'v:0', '-show_entries', 'stream=width,height',
        '-of', 'json', str(image), stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)
    try:
        data, _ = await asyncio.wait_for(inspection.communicate(), 15)
    except BaseException:
        if inspection.returncode is None:
            inspection.kill()
            await inspection.wait()
        raise
    try:
        stream = json.loads(data).get('streams', [])[0]
        width, height = int(stream['width']), int(stream['height'])
    except (ValueError, TypeError, IndexError, KeyError) as exc:
        raise ValueError('Unsupported picture or missing image dimensions.') from exc
    if not (1 <= width <= 8192 and 1 <= height <= 8192 and width * height <= 20_000_000):
        raise ValueError('Image dimensions exceed the safe processing limit.')
    output.parent.mkdir(parents=True, exist_ok=True)
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
               '-protocol_whitelist', 'file,pipe', '-threads', '2',
               '-filter_threads', '1', '-i', str(image),
               '-filter_complex',
               '[0:v:0]select=eq(n\\,0),scale=w=640:h=640:force_original_aspect_ratio=decrease,'
               'pad=ceil(iw/2)*2:ceil(ih/2)*2:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,loop=loop=-1:size=1:start=0[v]',
               '-map', '[v]', '-t', str(seconds), '-r', '10', '-an',
               '-c:v', 'mpeg4', '-q:v', '13', '-movflags', '+faststart', str(output)]
    process = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.PIPE)
    try:
        _, errors = await asyncio.wait_for(process.communicate(), timeout=timeout)
        if process.returncode or not output.exists() or output.stat().st_size == 0:
            raise ValueError('FFmpeg could not convert the picture into a video: ' +
                             errors.decode(errors='replace')[-180:])
        return output
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        output.unlink(missing_ok=True)
        raise
