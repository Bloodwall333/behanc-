"""DW 6.27.52: extrator isolado de vídeo único via yt-dlp.

Derivado do link_worker já existente; mantém validações DNS/HTTPS e limites.
Não altera a extração do /screen nem do /play.
No credentials, cookies or DRM handling. The parent always owns this process and
kills its process group on cancellation. Each retry uses a fresh directory so
stale fragment state cannot corrupt the next download.
"""
from __future__ import annotations

import argparse
import json
from urllib.parse import urlsplit
import subprocess
import shutil
import sys
import time
from pathlib import Path
from .network_safety import install_download_guard, public_https_url

MEDIA_SUFFIXES = {'.mp4', '.mkv', '.webm', '.mov', '.jpg', '.jpeg', '.png', '.webp', '.gif'}
VIDEO_SUFFIXES = {'.mp4', '.mkv', '.webm', '.mov'}


def emit(**event):
    print(json.dumps(event, ensure_ascii=True, separators=(',', ':')), flush=True)


def recoverable_error(reason: str) -> bool:
    """Retry file-system/fragment interruptions, not missing/auth-only videos."""
    reason = reason.lower()
    return any(token in reason for token in (
        '[errno 2]', 'no such file or directory', 'failed to download fragment',
        'unable to download video', 'unable to download fragment',
        'fragment not found', 'http error 503', 'http error 502', 'http error 500',
        'requested format is not available', 'requested format not available',
        'universal data for rehydration', 'unable to extract webpage video data',
        'unable to extract video data', 'unexpected response from webpage request',
        'temporarily unavailable', 'http error 429',
        'connection reset', 'timed out', 'temporary failure'))


def media_files(folder: Path, *, single_video=False):
    paths = sorted(path for path in folder.rglob('*') if path.is_file() and
                   path.suffix.lower() in MEDIA_SUFFIXES and
                   not any(part.endswith('.part') for part in path.parts) and
                   not any(tag in path.name.lower() for tag in ('.part-frag', '.temp')))
    return [path for path in paths if path.suffix.lower() in VIDEO_SUFFIXES] if single_video else paths


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument('--url', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--max-bytes', type=int, required=True)
    parser.add_argument('--max-seconds', type=int, required=True)
    parser.add_argument('--max-items', type=int, default=20)
    parser.add_argument('--max-total-bytes', type=int, default=150 * 1024 * 1024)
    parser.add_argument('--single-video', action='store_true')
    args = parser.parse_args()
    if not public_https_url(args.url):
        raise RuntimeError('Only a public HTTPS source is supported.')

    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    if args.max_bytes <= 0 or args.max_total_bytes <= 0 or args.max_items < 1:
        raise RuntimeError('Invalid extraction limits.')
    target = Path(args.output).resolve()
    target.mkdir(parents=True, exist_ok=True)

    downloaded_finished = set()
    completed_bytes = [0]
    last_progress = [0.0]
    announced = set()
    errors = []

    class Logger:
        def debug(self, msg):
            pass
        def warning(self, msg):
            pass
        def error(self, msg):
            errors.append(str(msg)[-500:])

    def filter_media(info, incomplete=False):
        if incomplete:
            return None
        key = str(info.get('id') or info.get('webpage_url') or 'media')
        if key not in announced:
            announced.add(key)
            emit(stage='identified', size=info.get('filesize') or info.get('filesize_approx'),
                 kind='media', source=str(info.get('extractor_key') or 'online'),
                 title=str(info.get('title') or 'Media')[:170],
                 item_index=len(announced), total_items=info.get('playlist_count'))
        duration = info.get('duration')
        if duration is not None and float(duration) > args.max_seconds:
            return 'Media exceeds the configured duration limit.'
        size = info.get('filesize') or info.get('filesize_approx')
        if size and int(size) > args.max_bytes:
            return 'Media exceeds the configured size limit.'
        return None

    def hook(event):
        status = event.get('status')
        if status == 'downloading':
            count = int(event.get('downloaded_bytes') or 0)
            if count > args.max_bytes:
                raise DownloadError('Individual media exceeds file-size limit.')
            if count + completed_bytes[0] > args.max_total_bytes:
                raise DownloadError('Collection exceeds total download size limit.')
            if time.monotonic() - last_progress[0] >= 0.8:
                last_progress[0] = time.monotonic()
                entry = event.get('info_dict') or {}
                emit(stage='downloading', downloaded=count,
                     total=event.get('total_bytes') or event.get('total_bytes_estimate'),
                     eta=event.get('eta'), speed=event.get('speed'),
                     item_index=entry.get('playlist_index'),
                     total_items=entry.get('playlist_count'))
        elif status == 'finished':
            filename = event.get('filename')
            if filename and str(filename) not in downloaded_finished:
                downloaded_finished.add(str(filename))
                try:
                    completed_bytes[0] += Path(filename).stat().st_size
                except OSError:
                    pass
            emit(stage='processing')

    def options(output: Path, *, fallback=False):
        opts = {
            'quiet': True, 'no_warnings': False, 'logger': Logger(),
            'noplaylist': args.single_video,
            'playlistend': 1 if args.single_video else args.max_items,
            'ignoreerrors': not args.single_video,
            'skip_download': False,
            # Rank resolution first; a 360p progressive stream must not replace
            # an available 720p stream merely to save merging time.
            'format': 'bv*[height<=720][fps<=30]+ba/b[height<=720][fps<=30]/b[height<=720]',
            'format_sort': ['res:720', 'fps:30', 'vcodec:h264', 'acodec:aac'],
            'merge_output_format': 'mp4',
            'outtmpl': str(output / '%(autonumber)03d-%(id)s.%(ext)s'),
            'restrictfilenames': True, 'overwrites': False,
            'max_filesize': args.max_bytes,
            'socket_timeout': 25,
            'retries': 4,
            'fragment_retries': 6 if args.single_video else 8,
            'extractor_retries': 3 if not args.single_video else 2,
            'retry_sleep_functions': {'fragment': lambda n: min(n, 3)},
            'match_filter': filter_media,
            'progress_hooks': [hook],
            # Concurrência configurada abaixo, sem depender de max_fragments()
            # FFmpeg must never download unvalidated manifest destinations.
            'hls_prefer_native': True,
            'external_downloader': {'default': 'native'}, 'proxy': '',
            'postprocessor_args': {'ffmpeg_i': ['-protocol_whitelist', 'file,pipe']},
            # Não substituir o user-agent completo do yt-dlp por 'Mozilla/5.0':
            # TikTok pode devolver desafio de JavaScript para cabeçalhos artificiais.
        }
        # Apenas neste worker DW: evitar o limite 720p/30fps do /screen.
        # Preferir um MP4 progressivo com som e imagem elimina merge lento;
        # se a origem só oferece outro contêiner, preservar o arquivo puro.
        # A ausência de marca d'água depende dos arquivos públicos da origem.
        # Primeiro um MP4 com áudio; se a origem só apresentar
        # trilhas separadas, permitir montagem via FFmpeg.
        # <=720p mp4 needs no re-encode; uncapped 'res' sort pulled 1080p/4K and was the main slowdown.
        opts['format'] = 'bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[height<=720]/b'
        opts['format_sort'] = ['res:720', 'vcodec:h264', 'acodec:aac']
        opts['noplaylist'] = True
        opts['playlistend'] = 1
        opts['concurrent_fragment_downloads'] = 1 if fallback else 3
        # Let yt-dlp use Deno by default. Add Node only if >=22.
        # Overriding js_runtimes without Deno would disable its default.
        node = shutil.which('node')
        if node:
            try:
                version = subprocess.check_output([node, '--version'], timeout=3, text=True).strip()
                if int(version.lstrip('v').split('.')[0]) >= 22:
                    opts['js_runtimes'] = {'deno': {}, 'node': {}}
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        return opts

    is_tiktok = (urlsplit(args.url).hostname or '').lower() in (
        'www.tiktok.com', 'tiktok.com', 'm.tiktok.com', 'vm.tiktok.com', 'vt.tiktok.com')
    max_attempts = 3 if is_tiktok else 2
    info = None
    final_paths = []
    last_failure = ''
    for attempt in range(1, max_attempts + 1):
        # Cada tentativa recebe pasta limpa; .part danificado não contamina a seguinte.
        folder = target / f'attempt_{attempt}'
        folder.mkdir(parents=True, exist_ok=True)
        try:
            errors.clear()
            with YoutubeDL(options(folder, fallback=attempt == 2)) as downloader:
                info = downloader.extract_info(args.url, download=True)
            final_paths = media_files(folder, single_video=args.single_video)
            if info and final_paths:
                break
            last_failure = ' | '.join(errors[-2:]) or 'No compatible media file was produced.'
        except Exception as exc:
            last_failure = str(exc)[:300] or type(exc).__name__
            if errors:
                last_failure += ' | ' + errors[-1][:200]
        # The first attempt may have left files or fragments. Never delete that
        # tree while yt-dlp or ffmpeg is still running: the context has exited.
        if attempt < max_attempts and recoverable_error(last_failure):
            shutil.rmtree(folder, ignore_errors=True)
            # A screen retry reuses yt-dlp's .part files and HTTP range resume;
            # validation stays the downloader's responsibility.
            completed_bytes[0] = 0
            downloaded_finished.clear()
            announced.clear()
            emit(stage='retry', message=f'Falha temporária; nova tentativa {attempt+1}/{max_attempts}.')
            if is_tiktok:
                time.sleep(min(attempt * 1.5, 4.0))
            continue
        raise RuntimeError(last_failure[:350])

    if not final_paths:
        raise RuntimeError((last_failure or 'No supported media found.')[:350])

    entries = info.get('entries') if isinstance(info, dict) else None
    entries = [entry for entry in entries if isinstance(entry, dict)] if entries is not None else [info]
    items, aggregate = [], 0
    for index, path in enumerate(final_paths):
        size = path.stat().st_size
        if not 0 < size <= args.max_bytes:
            continue
        if aggregate + size > args.max_total_bytes:
            emit(stage='limit', message='The collection exceeds the total size limit.')
            break
        aggregate += size
        entry = entries[index] if index < len(entries) else {}
        kind = ('photo' if path.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp') else
                'animation' if path.suffix.lower() == '.gif' else 'video')
        items.append({'path': str(path),
                      'title': str(entry.get('title') or info.get('title') or 'Media')[:170],
                      'duration': entry.get('duration') or info.get('duration'),
                      'kind': kind, 'size': size})
        if args.single_video:
            break
    if not items:
        raise RuntimeError('No supported media file was generated within size limits.')
    playlist_count = info.get('playlist_count') or info.get('n_entries') or len(entries)
    try:
        playlist_count = int(playlist_count)
    except (TypeError, ValueError):
        playlist_count = len(entries)
    emit(stage='result', items=items, count=len(items), size=aggregate,
         truncated=playlist_count > len(items) and not args.single_video,
         path=items[0]['path'], title=items[0]['title'], duration=items[0]['duration'])


if __name__ == '__main__':
    try:
        install_download_guard()
        run()
    except Exception as exc:
        emit(stage='error', message=f'{type(exc).__name__}: {str(exc)[:350]}')
        sys.exit(1)
