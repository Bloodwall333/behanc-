"""Clean Telegraph-first /music delivery with bounded, observable MP3 transfer.

The /play pipeline is intentionally unaffected. This module never re-encodes
album artwork onto music images, and never disables provider URL safeguards.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import signal
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

from .music_media import (MusicError, download_args, duration_label, filename_text,
                          learn_duration, refused, safe_meta_url)
from .network_safety import child_environment
from .web import public_url
from .workload import media_slot

LOG = logging.getLogger('media_guard.music.clean')
PROGRESS_PREFIX = 'MGPROGRESS|'
_NUMBER = re.compile(r'^\d+(?:\.\d+)?$')


def _number(value):
    value = str(value or '').strip()
    try:
        return float(value) if _NUMBER.fullmatch(value) else None
    except ValueError:
        return None


def size_label(n):
    if n is None:
        return 'unknown'
    number = float(n)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if number < 1024 or unit == 'GB':
            return f'{number:.1f} {unit}'
        number /= 1024


def progress_text(line):
    """Parse machine-readable yt-dlp progress, rejecting extra console noise."""
    line = line.strip().replace('\r', '')
    if PROGRESS_PREFIX not in line:
        return None
    fields = line.split(PROGRESS_PREFIX, 1)[1].split('|')
    if len(fields) != 5:
        return None
    done, exact_total, guessed_total, speed, eta = map(_number, fields)
    if done is None or done < 0:
        return None
    total = exact_total or guessed_total
    if total is not None and (total <= 0 or done > total * 1.05):
        total = None
    lines = ['Music · Downloading']
    if total:
        lines.append(f'Progress: {min(100, done / total * 100):.1f}%')
        lines.append(f'Data: {size_label(done)} / {size_label(total)}')
    else:
        lines.append(f'Data: {size_label(done)}')
    if speed and speed > 0:
        lines.append(f'Speed: {size_label(speed)}/s')
    if eta is not None and eta >= 0:
        minutes, secs = divmod(int(eta), 60)
        lines.append(f'ETA: {minutes}:{secs:02d}')
    return '\n'.join(lines)


class QuietStatus:
    def __init__(self, message):
        self.message = message
        self.previous = ''
        self.last_update = 0.0
        self.lock = asyncio.Lock()

    async def show(self, text, *, force=False):
        if self.message is None:
            return
        now = time.monotonic()
        if text == self.previous or (not force and now - self.last_update < 2.25):
            return
        async with self.lock:
            if text == self.previous:
                return
            try:
                await self.message.edit_text(text, read_timeout=10, write_timeout=12)
                self.previous = text
                self.last_update = time.monotonic()
            except Exception as exc:
                LOG.debug('Music status update skipped: %s', type(exc).__name__)


def _music_args(track, media):
    # Same format/bitrate as the original /music implementation. No quality loss.
    return [
        *download_args(media.max_duration, media.max_bytes), '--newline',
        '--progress-template', 'download:' + PROGRESS_PREFIX +
        '%(progress.downloaded_bytes)s|%(progress.total_bytes)s|'
        '%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s',
        '-x', '--audio-format', 'mp3', '--audio-quality', '160K',
        '-o', 'track.%(ext)s', '--', safe_meta_url(track.url),
    ]


async def tracked_download(media, track, folder: Path, status: QuietStatus):
    folder.mkdir(parents=True, exist_ok=True)
    if folder.is_symlink():
        raise MusicError('unsafe destination folder')
    argv = [sys.executable, '-m', 'bot.download_worker', *_music_args(track, media)]
    async with media._downloads:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=str(folder), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, start_new_session=True,
                env=dict(child_environment(), PYTHONPATH=str(Path(__file__).resolve().parent.parent)),
            )
        except OSError as exc:
            raise MusicError("can't start audio downloader") from exc
        errors = []
        try:
            async def drain():
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        return
                    line = raw.decode('utf-8', errors='replace').strip()[:700]
                    text = progress_text(line)
                    if text:
                        await status.show(text)
                    elif line:
                        errors.append(line)
                        if len(errors) > 8:
                            errors.pop(0)
            await asyncio.wait_for(drain(), timeout=205)
            rc = await asyncio.wait_for(proc.wait(), timeout=20)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
            raise
        if rc:
            LOG.warning('Music downloader refused track; exit=%s diagnostic=%s', rc, ' | '.join(errors[-2:])[:160])
            raise MusicError("couldn't download that track\n\ntry another public source")
        if error := refused('\n'.join(errors).encode(), media.max_duration):
            raise MusicError(str(error).partition('] ')[2])
        candidates = list(folder.glob('track.mp3'))
        if len(candidates) != 1 or candidates[0].is_symlink() or not candidates[0].is_file():
            raise MusicError("the audio provider didn't produce a valid MP3")
        size = candidates[0].stat().st_size
        if size <= 0 or size > media.max_bytes:
            raise MusicError('the MP3 exceeds the configured Telegram size limit')
        from .call_media import probe_media
        learn_duration(track, await probe_media(candidates[0]))
        return candidates[0]


async def publish_cover(service, track, chat_id):
    """Create a Telegraph preview; a failure never prevents MP3 delivery."""
    from .xp.telegraph_manager import node
    from telegram import LinkPreviewOptions
    try:
        publisher = service.xp.publisher
        pic = track.thumbnail if isinstance(track.thumbnail, str) else ''
        p = urlsplit(pic)
        if (not pic or len(pic) > 1024 or p.scheme != 'https'
                or not p.netloc or '@' in p.netloc or not public_url(pic)):
            pic = ''
        content = []
        if pic:
            content.append(node('figure', node('img', src=pic)))
        content.extend([
            node('h3', str(track.title)[:180]),
            node('p', 'Artist: ' + str(track.artist)[:140]),
            *([node('p', 'Duration: ' + duration_label(track.duration))] if track.duration else []),
            node('p', 'Source: ' + str(track.source)[:70]),
        ])
        token = await publisher.access_token()
        response = await asyncio.wait_for(publisher.request('createPage', {
            'access_token': token,
            'title': str(track.title)[:180],
            'content': json.dumps(content, ensure_ascii=False),
            'return_content': 'false',
        }), timeout=18)
        link = response.get('url', '')
        if not isinstance(link, str) or not link.startswith('https://telegra.ph/'):
            raise ValueError('Telegraph did not return a valid page')
        options = LinkPreviewOptions(is_disabled=False, url=link,
                                     prefer_large_media=True, show_above_text=True)
        # The linked x stays unobtrusive, matching the user's /play preview style.
        await service.bot.send_message(chat_id,
            '<a href="' + html.escape(link, quote=True) + '">x</a>',
            parse_mode='HTML', link_preview_options=options,
            read_timeout=15, write_timeout=15)
        return True
    except Exception as exc:
        LOG.warning('Telegraph music cover unavailable: %s', type(exc).__name__)
        return False


async def send_clean_music(music, query, user_id, chat_id, *, progress=None):
    """Drop-in replacement for Music.send_audio. Preserves chat gates and MP3 tags."""
    music.check_group(chat_id)
    status = QuietStatus(progress)
    async with music._outbound, media_slot(music.s):
        await status.show('Music · Searching', force=True)
        track = await music.media.lookup(query, user_id)
        root = music.s.config.data_dir
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='music_delivery_', dir=str(root)) as tmp:
            folder = Path(tmp)
            # Telegraph preview comes before the MP3, never a duplicate album photo.
            await status.show('Music · Preparing cover', force=True)
            # BE47_OPS_RUNTIME: cover publication overlaps audio retrieval.
            cover_task = asyncio.create_task(publish_cover(music.s, track, chat_id), name='be47-music-cover')
            artwork_task = asyncio.create_task(music.media.artwork(track, folder), name='be48-artwork')
            try:
                await status.show('Music · Downloading\nProgress: pending')
                path = await tracked_download(music.media, track, folder, status)
                has_preview = await cover_task
                cover, thumb = await artwork_task
            except BaseException:
                cover_task.cancel()
                artwork_task.cancel()
                await asyncio.gather(cover_task, artwork_task, return_exceptions=True)
                raise
            await asyncio.to_thread(music.media.embed_tags, track, path, thumb)
            if path.stat().st_size > music.media.max_bytes:
                raise MusicError('audio exceeds the upload limit after embedding tags')
            await status.show('Music · Sending MP3\n' + filename_text(track.title), force=True)
            with ExitStack() as stack:
                audio = stack.enter_context(path.open('rb'))
                thumbnail = stack.enter_context(thumb.open('rb'))
                await music.s.bot.send_audio(
                    chat_id, audio, thumbnail=thumbnail,
                    title=track.title[:64], performer=track.artist[:64],
                    duration=track.duration or None,
                    filename=filename_text(track.title) + '.mp3',
                    caption=f'{track.source} · {duration_label(track.duration)}',
                    read_timeout=120, write_timeout=180,
                )
            return track
