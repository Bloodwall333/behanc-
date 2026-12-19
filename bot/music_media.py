"""Public YouTube/SoundCloud metadata, bounded audio retrieval and album artwork.

No proprietary key is required. Providers can still refuse downloads; respect rights.
Untrusted inputs are passed as subprocess argument tokens, never through a shell.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .web import public_url
from .network_safety import child_environment

LOG = logging.getLogger('media_guard.music')
_HOSTS = frozenset({'youtube.com', 'www.youtube.com', 'music.youtube.com', 'm.youtube.com',
                    'youtu.be', 'soundcloud.com', 'www.soundcloud.com', 'm.soundcloud.com',
                    'on.soundcloud.com'})
MAX_JSON = 2_500_000

# MG_MUSIC_10MIN_62819: metadata validation shared by search and direct URLs.
def _safe_seconds(value):
    if isinstance(value,bool):return 0
    try:
        number=float(value)
        if 0<number<=86400 and number==number:
            return int(number) or 1
    except (ValueError,TypeError,OverflowError):pass
    return 0

def _track_seconds(info):
    for key in ('duration','length_seconds','media_duration'):
        sec=_safe_seconds(info.get(key))
        if sec:return sec
    value=info.get('duration_string')
    if isinstance(value,str) and re.fullmatch(r'\d{1,3}:\d\d(?::\d\d)?',value):
        bits=[int(x) for x in value.split(':')]
        if all(0<=x<60 for x in bits[1:]):
            return sum(v*60**i for i,v in enumerate(reversed(bits)))
    try:
        ms=float(info.get('approx_duration_ms') or 0)
        if 1000<=ms<=86400000:return int(ms/1000)
    except (ValueError,TypeError,OverflowError):pass
    return 0

def _select_music_info(raw):
    entries=raw.get('entries')
    if entries is None:return raw
    if not isinstance(entries,list):return None
    valid=[e for e in entries if isinstance(e,dict)]
    # Explicitly choose a song within the allowed 10 minutes, not a 3h live mix.
    return next((e for e in valid if 1<=_track_seconds(e)<=600),valid[0] if valid else None)



class MusicError(ValueError):
    """Safe, user-readable music failure."""


def source_query(text: str) -> str:
    value = (text or '').strip()
    if not value or len(value) > 240 or '\x00' in value or '\n' in value:
        raise MusicError('Provide a song name or a supported YouTube/SoundCloud URL (max 240 characters).')
    if re.match(r'^[a-zA-Z][\w+.-]*:', value) or value.startswith('//'):
        parsed = urlsplit(value)
        if parsed.scheme != 'https' or not public_url(value) or (parsed.hostname or '').lower() not in _HOSTS:
            raise MusicError('Only public HTTPS YouTube and SoundCloud links are supported.')
        return value
    if '/' in value and (value.startswith('www.') or value.startswith('youtube.') or value.startswith('soundcloud.')):
        raise MusicError('Use a full HTTPS music URL.')
    return 'ytsearch3:' + value


def safe_meta_url(value: str) -> str:
    if not isinstance(value, str):
        raise MusicError('The selected source did not provide a playable URL.')
    parsed = urlsplit(value)
    if parsed.scheme != 'https' or not public_url(value) or (parsed.hostname or '').lower() not in _HOSTS:
        raise MusicError('The selected music source is not an approved public URL.')
    return value


def filename_text(value: str) -> str:
    cleaned = re.sub(r'[\x00-\x1f\\/:*?"<>|]+', ' ', value or 'Music')
    return re.sub(r'\s+', ' ', cleaned).strip(' .')[:85] or 'Music'


async def command(args: list[str], *, timeout: int, cwd: Path | None = None) -> bytes:
    """Execute yt-dlp with an enforced deadline and no shell expansion."""
    from .loop_metrics import metrics
    async with metrics.timed('ytdlp'):
        return await _command(args, timeout=timeout, cwd=cwd)


async def _command(args: list[str], *, timeout: int, cwd: Path | None = None) -> bytes:
    try:
        proc = await asyncio.create_subprocess_exec(sys.executable, '-m', 'bot.download_worker', *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd) if cwd else None, start_new_session=True,
            env=dict(child_environment(), PYTHONPATH=str(Path(__file__).resolve().parent.parent)))
    except (OSError, FileNotFoundError) as exc:
        raise MusicError('Cannot start yt-dlp. Install the music dependencies first.') from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        # yt-dlp sometimes forks FFmpeg. Kill the entire subprocess group.
        import signal
        try: os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError: pass
        await proc.communicate()
        raise
    if len(out) > MAX_JSON and '--dump-single-json' in args:
        raise MusicError('The music provider returned an oversized metadata response.')
    if proc.returncode:
        diagnostic = err.decode(errors='replace')[-550:]
        LOG.warning('Music source failure: %s', diagnostic.replace('\n', ' ')[:300])
        raise MusicError('The track is unavailable, restricted, or the provider refused the request. Try another link.')
    return out


@dataclass(frozen=True)
class Track:
    title: str
    artist: str
    duration: int
    url: str
    thumbnail: str
    source: str
    requester: int = 0


class MusicMedia:
    def __init__(self, web, *, max_duration=1200, max_mb=45):
        self.web = web
        self.max_duration = min(600, max(1, int(max_duration)))
        self.max_bytes = max_mb * 1024 * 1024
        self._downloads = asyncio.Semaphore(2)

    async def lookup(self, query, requester=0):
        source = source_query(query)
        try:
            raw = await command(['--ignore-config', '--no-playlist', '--no-warnings',
                                 '--dump-single-json', '--skip-download', '--socket-timeout', '15',
                                 '--', source], timeout=15)
        except asyncio.TimeoutError as exc:
            raise MusicError('Music search timed out.') from exc
        try:
            info = json.loads(raw)
            info = _select_music_info(info)
            if not isinstance(info, dict):
                raise MusicError('No matching song was found.')
            url = safe_meta_url(info.get('webpage_url') or info.get('original_url') or '')
            length = _track_seconds(info)
            if length == 0:
                raise MusicError('Duração da música indisponível nos metadados. Envie outro link ou busque pelo nome.')
            if length > self.max_duration:
                raise MusicError('Apenas músicas de 1 segundo até 10 minutos são aceitas.')
            title = str(info.get('track') or info.get('title') or 'Untitled')[:160]
            artist = str(info.get('artist') or info.get('uploader') or info.get('creator') or 'Unknown artist')[:110]
            thumb = info.get('thumbnail') or ''
            if not isinstance(thumb, str) or not public_url(thumb):
                thumb = ''
            return Track(title, artist, length, url, thumb,
                         'SoundCloud' if 'soundcloud' in urlsplit(url).netloc else 'YouTube', requester)
        except (ValueError, TypeError, StopIteration, json.JSONDecodeError) as exc:
            if isinstance(exc, MusicError): raise
            raise MusicError('Unable to interpret the track metadata.') from exc

    async def download_voice(self, track: Track, folder: Path):
        """Fast, lossless-of-source voice path: download best native audio.

        Avoid the forced 160 kbps MP3 conversion used only for sending /music.
        The FFmpeg call engine decodes M4A/WebM/Opus directly. No resampling
        or audio postprocessing is required before the call starts.
        """
        folder.mkdir(parents=True, exist_ok=True)
        async with self._downloads:
            try:
                await command(['--ignore-config', '--no-playlist', '--no-warnings',
                               '--no-progress', '--socket-timeout', '16',
                               '--retries', '2', '--fragment-retries', '2',
                               '--max-filesize', f'{self.max_bytes // (1024*1024)}M',
                               '-f', 'bestaudio/best', '--no-mtime',
                               '--concurrent-fragments', '4',
                               '-o', 'voice.%(ext)s', '--', safe_meta_url(track.url)],
                              timeout=90, cwd=folder)
            except asyncio.TimeoutError as exc:
                raise MusicError('Native audio download timed out.') from exc
            candidates = [item for item in folder.glob('voice.*')
                          if item.suffix.lower() in ('.m4a', '.mp4', '.webm', '.opus', '.ogg',
                                                     '.mp3', '.aac', '.flac', '.wav') and item.is_file()]
            if len(candidates) != 1 or not 0 < candidates[0].stat().st_size <= self.max_bytes:
                raise MusicError('Source did not provide one supported audio-only file.')
            # Reject bogus HTML files and unexpected audio-less containers.
            from .call_media import probe_media
            data = await probe_media(candidates[0])
            if not any(item.get('codec_type') == 'audio' for item in data.get('streams', [])):
                raise MusicError('Native media file does not contain an audio stream.')
            return candidates[0]

    async def download(self, track: Track, folder: Path):
        """Download best available audio and transcode to Telegram-friendly 160 kbps MP3."""
        folder.mkdir(parents=True, exist_ok=True)
        async with self._downloads:
            try:
                await command(['--ignore-config', '--no-playlist', '--no-warnings', '--no-progress',
                               '--socket-timeout', '20', '--retries', '2', '--fragment-retries', '2',
                               '--max-filesize', f'{self.max_bytes // (1024*1024)}M',
                               '-f', 'bestaudio/best', '-x', '--audio-format', 'mp3',
                               '--audio-quality', '160K', '--no-mtime',
                               '-o', 'track.%(ext)s', '--', safe_meta_url(track.url)],
                              timeout=200, cwd=folder)
            except asyncio.TimeoutError as exc:
                raise MusicError('Audio download timed out.') from exc
            files = list(folder.glob('track.mp3'))
            if not files or not files[0].is_file() or files[0].stat().st_size == 0:
                raise MusicError('The provider did not supply a usable MP3 file.')
            if files[0].stat().st_size > self.max_bytes:
                raise MusicError('The audio exceeds the safe Telegram upload limit.')
            return files[0]

    async def artwork(self, track: Track, folder: Path):
        """Never JPEG-encode or resample images on the Telegram update loop."""
        raw = None
        if track.thumbnail:
            try:
                payload, _, _ = await self.web.bytes(track.thumbnail, limit=4_000_000)
                if payload and len(payload)<=4_000_000: raw = payload
            except Exception as exc:
                LOG.debug('Artwork fetch failed: %s', type(exc).__name__)
        from .lag_guard_v62857 import image_lane
        async with image_lane():
            return await asyncio.to_thread(_be57_artwork_sync, raw, folder)

    @staticmethod
    def embed_tags(track: Track, mp3: Path, thumbnail: Path):
        """Attach ID3 title, artist and cover, for a cover inside Telegram's player."""
        from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TIT2, TPE1
        try: tags = ID3(mp3)
        except ID3NoHeaderError: tags = ID3()
        tags.delall('APIC')
        tags.add(TIT2(encoding=3, text=track.title))
        tags.add(TPE1(encoding=3, text=track.artist))
        tags.add(APIC(encoding=3, mime='image/jpeg', type=3, desc='Cover', data=thumbnail.read_bytes()))
        tags.save(mp3, v2_version=3)


def duration_label(seconds):
    seconds = max(0, int(seconds))
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02}:{sec:02}' if hours else f'{minutes}:{sec:02}'

# MediaGuard V5.7.7 music-only reliability hook.
from .music_reliability_v577 import install as _install_music_recovery_v577
_install_music_recovery_v577(globals())

# MediaGuard V5.7.8 name-search fallback.
from .media_upgrade_v578 import install_music as _v578_install_music
_v578_install_music(globals())



def _be57_artwork_sync(raw, folder):
    """Bounded Pillow conversion; returns same filenames/quality as the old method."""
    from PIL import Image, ImageDraw, ImageOps
    canvas = None
    if raw:
        try:
            with Image.open(io.BytesIO(raw)) as image:
                if max(image.size)>4096 or image.width*image.height>12_000_000:
                    raise MusicError('Album artwork dimensions exceed limit.')
                image.verify()
            with Image.open(io.BytesIO(raw)) as image:
                canvas=ImageOps.fit(image.convert('RGB'), (900,900), method=Image.Resampling.LANCZOS)
        except (OSError, ValueError, MusicError, Image.DecompressionBombError):
            canvas=None
    if canvas is None:
        canvas=Image.new('RGB',(900,900),(18,21,29))
        draw=ImageDraw.Draw(canvas)
        draw.rounded_rectangle((110,110,790,790),radius=72,outline=(96,116,153),width=5)
        draw.text((165,360),'MEDIA GUARD',fill=(235,239,246))
        draw.text((165,415),'AUDIO SESSION',fill=(149,174,218))
    large=folder/'cover.jpg'
    canvas.save(large,'JPEG',quality=88,optimize=True)
    mini=canvas.resize((320,320), Image.Resampling.LANCZOS)
    thumbnail=folder/'thumbnail.jpg'
    mini.save(thumbnail,'JPEG',quality=80,optimize=True)
    if thumbnail.stat().st_size>=195_000:
        mini.save(thumbnail,'JPEG',quality=65,optimize=True)
    return large,thumbnail

# BEHANC_YOUTUBE_V62903: additive media retrieval compatibility hook.
from .behanc_youtube_v62903 import install as _install_youtube62903
_install_youtube62903(globals())
