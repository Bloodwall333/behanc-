"""Dedicated downloader process: no bot login, no Telegram calls, no secrets."""
from __future__ import annotations
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlsplit


def public_platform(url):
    try:
        p = urlsplit(url)
        host = (p.hostname or '').lower().rstrip('.')
        allowed = ('tiktok.com', 'youtube.com', 'youtu.be', 'instagram.com',
                   'reddit.com', 'redd.it')
        return (p.scheme == 'https' and p.port in (None, 443)
                and not p.username and not p.password and '\\' not in url
                and not any(ord(c) < 33 for c in url)
                and any(host == x or host.endswith('.' + x) for x in allowed))
    except (ValueError, TypeError):
        return False


def probe(file):
    result = subprocess.run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
        '-show_entries', 'stream=codec_type,codec_name,width,height:format=duration',
        '-of', 'json', str(file)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=15, check=True)
    if len(result.stdout) > 65536:
        raise ValueError('probe_limit')
    info = json.loads(result.stdout)
    streams = info.get('streams', [])
    video = next((x for x in streams if x.get('codec_type') == 'video'), None)
    if not video or not all(1 < int(video.get(k, 0)) <= 4096 for k in ('width', 'height')):
        raise ValueError('invalid_video')
    duration = float(info.get('format', {}).get('duration') or 0)
    if not math.isfinite(duration) or not 7 <= duration <= 110:
        raise ValueError('duration_outside_7_110_seconds')
    return video, next((x for x in streams if x.get('codec_type') == 'audio'), None), duration


def perform(payload):
    # Reuse the project's actual connection-level guard in this isolated
    # process. Native C HTTP backends are not enabled by this worker.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from bot.network_safety import install_download_guard
    install_download_guard()
    import yt_dlp
    options = {'quiet': True, 'no_warnings': True, 'noprogress': True,
               'socket_timeout': 8, 'retries': 1, 'extractor_retries': 1,
               'fragment_retries': 1, 'concurrent_fragment_downloads': 1,
               'cachedir': False, 'usenetrc': False, 'proxy': '',
               'external_downloader': 'native', 'enable_file_urls': False,
               'impersonate': None, 'noplaylist': True}
    if payload.get('op') == 'search':
        query = str(payload.get('query', ''))[:150]
        if not query.strip():
            raise ValueError('query_missing')
        options.update(extract_flat=True, skip_download=True, noplaylist=False, playlistend=6)
        with yt_dlp.YoutubeDL(options) as dl:
            info = dl.extract_info('ytsearch6:' + query, download=False)
        rows = []
        for item in (info or {}).get('entries', [])[:6]:
            if not isinstance(item, dict):
                continue
            url = item.get('webpage_url') or item.get('url') or ''
            if not public_platform(url):
                continue
            rows.append({'url': url, 'title': str(item.get('title') or '')[:220],
                         'duration': item.get('duration'), 'provider': 'youtube'})
        return rows
    url = str(payload.get('url', ''))
    if not public_platform(url):
        raise ValueError('unsupported_public_platform')
    folder = Path(payload['directory']).resolve(strict=True)
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError('invalid_destination')
    maximum = max(1024 * 1024, min(int(payload.get('max_bytes', 32 * 1024**2)), 45 * 1024**2))
    if shutil.disk_usage(folder).free < maximum * 4 + 128 * 1024**2:
        raise ValueError('insufficient_storage')
    def progress(data):
        if int(data.get('downloaded_bytes') or 0) > maximum * 2:
            raise ValueError('download_size_limit')
        if shutil.disk_usage(folder).free < 128 * 1024**2:
            raise ValueError('storage_reserve')
    options.update(outtmpl=str(folder / 'source.%(ext)s'), max_filesize=maximum * 2,
        progress_hooks=[progress], merge_output_format='mp4',
        format='best[ext=mp4][vcodec^=avc1][acodec!=none]/bestvideo[height<=1080][vcodec^=avc1]+bestaudio/best[height<=1080]/best')
    with yt_dlp.YoutubeDL(options) as dl:
        info = dl.extract_info(url, download=True)
    if not isinstance(info, dict) or info.get('is_live'):
        raise ValueError('no_finite_video')
    files = [p for p in folder.iterdir() if p.is_file() and not p.is_symlink()
             and p.name.startswith('source.') and p.suffix in ('.mp4', '.mkv', '.webm', '.mov')]
    if not files:
        raise ValueError('no_downloaded_file')
    source = max(files, key=lambda x: x.stat().st_size)
    if source.stat().st_size > maximum * 2:
        raise ValueError('source_size_limit')
    video, audio, duration = probe(source)
    compatible = source.suffix == '.mp4' and video.get('codec_name') == 'h264' and (
        not audio or audio.get('codec_name') == 'aac')
    if compatible:
        output = source
    else:
        output = folder / 'telegram.mp4'
        command = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
            '-protocol_whitelist', 'file,pipe', '-threads', '1', '-filter_threads', '1',
            '-i', str(source), '-map', '0:v:0', '-map', '0:a:0?',
            '-c:v', 'copy' if video.get('codec_name') == 'h264' else 'libx264']
        if video.get('codec_name') != 'h264':
            command += ['-preset', 'veryfast', '-crf', '20', '-pix_fmt', 'yuv420p']
        command += ['-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', '-fs', str(maximum), str(output)]
        subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60, check=True)
    checked_video, checked_audio, checked_duration = probe(output)
    if audio and not checked_audio:
        raise ValueError('audio_lost_during_conversion')
    if abs(duration - checked_duration) > .8 or not 1 <= output.stat().st_size <= maximum:
        raise ValueError('truncated_or_oversized_output')
    # Decode a frame: an HTML/error payload or malformed MP4 is not delivered.
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
        '-i', str(output), '-map', '0:v:0', '-frames:v', '1', '-f', 'null', '-'],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=12, check=True)
    return {'path': str(output), 'title': str(info.get('title') or '')[:220],
            'duration': checked_duration, 'has_audio': bool(checked_audio),
            'width': checked_video['width'], 'height': checked_video['height'],
            'id': str(info.get('id') or '')[:100]}


if __name__ == '__main__':
    try:
        payload = json.loads(sys.stdin.buffer.read(16385))
        result = perform(payload)
        print(json.dumps({'ok': True, 'result': result}))
    except Exception as error:
        # Provider exceptions can include URLs, headers or credentials.
        print(json.dumps({'ok': False, 'error': type(error).__name__}))
        raise SystemExit(1)
