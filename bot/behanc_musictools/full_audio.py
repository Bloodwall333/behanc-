"""Extract the *entire submitted recording* as audio when sufficiently long.

Identification uses a separate 10-second excerpt; this module never treats the
Shazam excerpt, a commercial preview, or an unrelated YouTube search hit as a
full-length recording. It will not download unverified copyrighted media.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import shutil
import tempfile

LOG = logging.getLogger('behanc.musictools.full_audio')
MAX_SOURCE_BYTES = 20_000_000
MAX_OUTPUT_BYTES = 47_000_000
MIN_DURATION_SECONDS = 45
MAX_DURATION_SECONDS = 1200
EXTENSIONS = frozenset({'mp4','mov','mkv','m4a','mp3','ogg','oga','webm','wav','aac','flac'})


class FullMediaUnavailable(ValueError):
    pass


async def _run(cmd: list[str], timeout: int) -> tuple[int, bytes]:
    process = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise FullMediaUnavailable('media_processing_timeout') from exc
    return process.returncode, stdout[:2048]


async def full_source_audio(raw: bytes, ext: str) -> tuple[bytes, int]:
    """Return a complete audio conversion from the submitted file, not a sample.

    Does not claim that a supplied video contains the entire *identified song*;
    it only guarantees the entire available source audio (subject to max length).
    """
    if not isinstance(raw, bytes) or not 2_000 <= len(raw) <= MAX_SOURCE_BYTES:
        raise FullMediaUnavailable('invalid_media_size')
    if ext not in EXTENSIONS:
        raise FullMediaUnavailable('unsupported_format')
    ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
    if not ffmpeg or not ffprobe:
        raise FullMediaUnavailable('ffmpeg_or_ffprobe_missing')
    with tempfile.TemporaryDirectory(prefix='behanc_find_full_') as td:
        input_file = Path(td) / ('source.' + ext)
        output_file = Path(td) / 'full.mp3'
        input_file.write_bytes(raw)
        rc, stdout = await _run([ffprobe,'-v','error','-select_streams','a:0',
            '-show_entries','format=duration','-of','default=noprint_wrappers=1:nokey=1',str(input_file)], 14)
        if rc != 0:
            raise FullMediaUnavailable('audio_stream_unavailable')
        try:
            duration = float(stdout.strip())
        except (ValueError, OverflowError):
            raise FullMediaUnavailable('duration_unavailable') from None
        if not MIN_DURATION_SECONDS <= duration <= MAX_DURATION_SECONDS:
            raise FullMediaUnavailable('source_not_full_length')
        cmd = [ffmpeg,'-nostdin','-hide_banner','-loglevel','error','-y','-i',
               str(input_file),'-map','0:a:0','-vn','-ac','2','-ar','44100',
               '-c:a','libmp3lame','-b:a','128k',str(output_file)]
        rc, _ = await _run(cmd, 70)
        if rc != 0 or not output_file.is_file():
            raise FullMediaUnavailable('full_audio_conversion_failed')
        size = output_file.stat().st_size
        if not 15_000 < size < MAX_OUTPUT_BYTES:
            raise FullMediaUnavailable('full_audio_size_out_of_bounds')
        audio = output_file.read_bytes()
        if not audio.startswith((b'ID3',b'\xff\xfb',b'\xff\xf3',b'\xff\xf2')):
            raise FullMediaUnavailable('invalid_mp3_content')
        LOG.info('find full_source_audio prepared duration_s=%s bytes=%s',int(duration),len(audio))
        return audio,int(duration)
