"""BEHANC /screen 6.29.11.1: safe yt-dlp download planner.

Only influences single-video /screen, and only if hooked by the versioned patch.
No media transcoding, Telegram traffic, cookies, bandwidth throttling bypass, or
changes to the /download command. All nonselected formats remain in fallback.
"""
from __future__ import annotations
import os
from urllib.parse import urlsplit

_YOUTUBE_HOSTS = frozenset((
    'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com',
    'youtu.be', 'www.youtu.be',
))

def _enabled(name: str, default='1') -> bool:
    return os.getenv(name, default).strip().lower() not in ('0','false','off','no')

def _int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def tune_options(options: dict, url: str, *, fallback: bool, operator_cap: int, fps_limit: int = 30) -> dict:
    """Return a new options map. Preserve ALL input settings outside two fields.

    Prefer a native multiplexed 720p <=30fps video when offered, otherwise the
    original selection expression is used unchanged. This can avoid one audio
    download and an FFmpeg merge without dropping 720p for a 360p alternative.
    Download fragment parallelism is bounded by operator's SCREEN_YTDLP_FRAGMENTS
    safety limit. A fallback retry stays sequential to avoid multiplying load.
    """
    result = dict(options)
    if fallback:
        return result
    if not _enabled('BEHANC_SCREEN11_FAST', '1'):
        return result
    # yt-dlp only, screen only, no modifications to /download or native streams.
    try:
        host = (urlsplit(url).hostname or '').lower()
    except (ValueError, TypeError):
        host = ''
    if host in _YOUTUBE_HOSTS and _enabled('BEHANC_SCREEN11_MUX_FIRST'):
        original = str(result.get('format', ''))
        fps = 60 if fps_limit == 60 else 30
        prefix = f'b[height=720][fps<={fps}]/'
        if original and not original.startswith(prefix):
            # Full fallback expression is retained for sites without combined AV.
            result['format'] = prefix + original
    # Cap per operator configuration, never spawn extra independent downloads.
    current = int(result.get('concurrent_fragment_downloads') or 1)
    cap = min(4, max(1, int(operator_cap)), _int_env('BEHANC_SCREEN11_FRAGMENTS', 4, 1, 4))
    if cap != current:
        result['concurrent_fragment_downloads'] = cap
    return result
