"""Bounded Zone API client for Shazam and the public tapas endpoint."""
from __future__ import annotations

import asyncio
from io import BytesIO
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import unicodedata
from urllib.parse import urlsplit

import httpx

SHAZAM = 'https://zone.api.br/api/shazam'
TAP = 'https://zone.api.br/api/aleatorio/tapas'
MAX_INPUT = 20_000_000
MAX_OUTPUT = 16_000_000
TRUSTED_MEDIA = frozenset({'cdn.zone.api.br'})
TRUSTED_PREVIEWS = ('itunes.apple.com', 'audio-ssl.itunes.apple.com', 'music.apple.com')
TRUSTED_COVERS = ('mzstatic.com', 'ytimg.com', 'ggpht.com', 'googleusercontent.com', 'sndcdn.com', 'scdn.co', 'spotifycdn.com', 'deezer.com')


LOG = logging.getLogger('behanc.musictools.zone')


class ZoneFailure(Exception):
    """Public, categorized Zone API error. Never embeds API keys or raw URLs."""

    def __init__(self, message: str, *, code: str = 'unknown', http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


# Public messages are deliberately stable. Provider-owned `msg`/`erro` fields
# are used only to select a category and are NEVER echoed into group chats.
_MESSAGES = {
    'no_match': 'No matching music was found in this audio.',
    'bad_input': 'Audio was rejected. Send a valid clip with audible music.',
    'auth': 'Music identification is unavailable: API key or quota needs administrator attention.',
    'rate_limit': 'Music identification is rate-limited. Please try again later.',
    'maintenance': 'Music identification is under maintenance. Please try again later.',
    'conversion': 'The identification provider could not process this audio. A compatible format will be tried when available.',
    'local_conversion': 'No decodable audio stream was found in the submitted media.',
    'server': 'Music identification service failed temporarily. Please try again later.',
    'network': 'Music identification service could not be reached. Please try again later.',
    'timeout': 'Music identification exceeded the provider response deadline.',
    'bad_response': 'Music identification returned an invalid response.',
}


def _failure(code: str, status: int | None = None) -> ZoneFailure:
    return ZoneFailure(_MESSAGES.get(code, _MESSAGES['server']), code=code, http_status=status)


def _failure_from_message(message: object, *, status: int | None = None,
                          identified: object = None) -> ZoneFailure:
    value = str(message or '')[:400].casefold()
    value = ''.join(c for c in unicodedata.normalize('NFKD',value) if unicodedata.category(c) != 'Mn')
    if any(x in value for x in ('not identif', 'not recogniz', 'no match', 'não identif',
                                'nao identif', 'nao reconhec', 'nao encontr', 'not found music', 'not found', 'no result')):
        return _failure('no_match', status)
    if any(x in value for x in ('apikey', 'api key', 'quota', 'crédito', 'credito',
                                'expired', 'expirad', 'key invalid', 'invalid key', 'plano')):
        return _failure('auth', status)
    if any(x in value for x in ('rate limit', 'too many', 'flood', 'limite de req')):
        return _failure('rate_limit', status)
    if any(x in value for x in ('maintenance', 'manutenção', 'manutencao', 'temporarily offline')):
        return _failure('maintenance', status)
    if any(x in value for x in ('convert', 'convers', 'conversion', 'codec', 'decod', 'formato',
                                'audio vazio', 'áudio vazio')):
        return _failure('conversion', status)
    if any(x in value for x in ('timeout', 'timed out', 'tempo esgot', 'tempo limite')):
        return _failure('timeout', status)
    if status == 404 or identified is False:
        return _failure('no_match', status)
    if status == 400:
        return _failure('bad_input', status)
    if status == 403:
        return _failure('auth', status)
    if status == 429:
        return _failure('rate_limit', status)
    if status == 503:
        return _failure('maintenance', status)
    return _failure('server', status)


def secret(data_dir: Path) -> str:
    env = os.environ.get('BEHANC_ZONE_API_KEY', '').strip()
    if env:
        return env
    for path in (data_dir / 'gen/zone.json', data_dir / 'tts/kordix.json', data_dir / 'zone/shazam.json'):
        if not path.is_file() or path.is_symlink():
            continue
        if path.stat().st_mode & 0o077:
            raise ZoneFailure('API settings file has insecure permissions', code='auth')
        try:
            data = json.loads(path.read_text('utf8'))
            val = str(data.get('apikey') or data.get('key') or '').strip()
            if val:
                return val
        except (OSError, ValueError, TypeError):
            raise ZoneFailure('Invalid API configuration', code='auth') from None
    raise ZoneFailure('Zone API key not configured', code='auth')


def youtube_url(text: str) -> str | None:
    if not isinstance(text, str) or not 0 < len(text) <= 450:
        return None
    try:
        p = urlsplit(text)
    except ValueError:
        return None
    host = (p.hostname or '').casefold().rstrip('.')
    if p.scheme == 'https' and host in ('youtu.be','youtube.com','www.youtube.com','m.youtube.com','music.youtube.com') and p.path:
        return text
    return None


def trusted_url(text: str | None, *, cover: bool = False, preview: bool = False) -> str | None:
    if not isinstance(text, str) or not 0 < len(text) < 2000:
        return None
    try:
        p=urlsplit(text)
        host=(p.hostname or '').casefold().rstrip('.')
        if p.scheme != 'https' or not host or p.port not in (None,443) or p.username or p.password:
            return None
        ipaddress.ip_address(host)
        return None
    except ValueError:
        if 'host' not in locals() or not host:
            return None
    if preview:
        if not any(host == x or host.endswith('.'+x) for x in TRUSTED_PREVIEWS):
            return None
    elif cover:
        if not any(host == x or host.endswith('.'+x) for x in TRUSTED_COVERS):
            return None
    elif host not in TRUSTED_MEDIA:
        return None
    return text


async def download(client: httpx.AsyncClient, url: str, *, cap: int = MAX_OUTPUT, cover: bool = False, preview: bool = False) -> tuple[bytes, str]:
    safe = trusted_url(url, cover=cover, preview=preview)
    if not safe:
        raise ZoneFailure('Untrusted media URL')
    try:
        async with client.stream('GET', safe) as res:
            res.raise_for_status()
            typ=res.headers.get('content-type','').split(';')[0].strip().lower()
            if cover and not typ.startswith('image/'):
                raise ZoneFailure('Invalid cover content type')
            if not cover and typ not in ('image/gif','image/jpeg','image/png','image/webp','video/mp4','audio/mp4','audio/mpeg','audio/aac','audio/x-m4a','application/octet-stream'):
                raise ZoneFailure('Unsupported media type')
            declared=int(res.headers.get('content-length') or 0)
            if declared > cap:
                raise ZoneFailure('Media exceeds size cap')
            parts = bytearray()
            async for chunk in res.aiter_bytes(64*1024):
                parts.extend(chunk)
                if len(parts) > cap:
                    raise ZoneFailure('Media exceeds size cap')
            return bytes(parts), typ
    except httpx.HTTPError:
        raise ZoneFailure('Media unavailable') from None


async def short_audio(raw: bytes, ext: str = 'mp4', *, start_seconds: int = 0,
                      format: str = 'mp3') -> tuple[bytes, str]:
    """Create a verified 10-second, mono, standard codec excerpt.

    Never send video bytes or unconverted input to the Shazam endpoint.
    On confirmed provider conversion failure callers may re-encode the SAME
    excerpt as PCM WAV once, not retry indefinitely or charge on timeouts.
    """
    if not isinstance(raw, (bytes, bytearray)) or not 100 <= len(raw) <= MAX_INPUT:
        raise _failure('bad_input')
    if not isinstance(start_seconds,int) or not 0 <= start_seconds <= 120:
        raise _failure('bad_input')
    if format not in ('mp3', 'wav'):
        raise _failure('bad_input')
    if ext not in ('mp4','m4a','mp3','ogg','oga','webm','wav','aac','flac','mov','mkv'):
        raise _failure('bad_input')
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        raise _failure('local_conversion')
    with tempfile.TemporaryDirectory(prefix='behanc_find_') as directory:
        source=Path(directory)/('source.'+ext)
        target=Path(directory)/('sample.'+format)
        source.write_bytes(raw)
        command=[ffmpeg,'-nostdin','-hide_banner','-loglevel','error',
                 '-y','-ss',str(start_seconds),'-i',str(source),'-t','10',
                 '-map','0:a:0','-vn','-ac','1','-ar','44100']
        if format=='mp3':
            command += ['-c:a','libmp3lame','-b:a','96k']
        else:
            command += ['-c:a','pcm_s16le']
        command.append(str(target))
        process=await asyncio.create_subprocess_exec(*command,
            stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)
        try:
            _, error = await asyncio.wait_for(process.communicate(),timeout=25)
        except asyncio.TimeoutError:
            process.kill()
            await process.communicate()
            raise _failure('local_conversion') from None
        if process.returncode != 0 or not target.is_file():
            LOG.warning('find local transcoding failed status=%s fmt=%s',
                        process.returncode,format)
            raise _failure('local_conversion')
        data=target.read_bytes()
        if not 2_000 <= len(data) <= 3_000_000:
            LOG.warning('find local transcoding produced invalid size=%s',len(data))
            raise _failure('local_conversion')
        if format=='mp3':
            if not (data.startswith(b'ID3') or data.startswith((b'\xff\xfb', b'\xff\xf3',b'\xff\xf2'))):
                raise _failure('local_conversion')
        elif not data.startswith(b'RIFF') or data[8:12]!=b'WAVE':
            raise _failure('local_conversion')
        return data,'sample.'+format


def decode_shazam(payload: dict) -> dict:
    """Validate provider metadata without treating every failure as no-match."""
    if not isinstance(payload, dict):
        raise _failure('bad_response')
    status = payload.get('status')
    recognized = payload.get('identified')
    if status is not True:
        declared_code = payload.get('code') or payload.get('statusCode')
        if isinstance(declared_code, int) and declared_code in (400,403,404,429,500,502,503,504):
            raise _remote_failure(declared_code, payload)
        detail = ' '.join(str(payload.get(field) or '') for field in ('msg', 'erro', 'error'))
        raise _failure_from_message(detail, identified=None)
    if recognized is not True:
        if recognized is False:
            raise _failure('no_match')
        raise _failure('bad_response')
    r = payload.get('result')
    if not isinstance(r, dict):
        raise _failure('bad_response')
    title = str(r.get('title') or '').strip()[:140]
    artist = str(r.get('artist') or '').strip()[:140]
    if not title or not artist:
        raise _failure('bad_response')
    media = r.get('media') if isinstance(r.get('media'), dict) else {}
    links = r.get('links') if isinstance(r.get('links'), dict) else {}
    yt = r.get('youtube') if isinstance(r.get('youtube'), dict) else {}
    return {'title': title, 'artist': artist,
            'album': str(r.get('album') or '')[:140], 'genre': str(r.get('genre') or '')[:100],
            'release_date': str(r.get('release_date') or '')[:60],
            'cover': trusted_url(media.get('image'), cover=True),
            'preview': trusted_url(media.get('preview'), preview=True),
            'shazam': links.get('shazam') if isinstance(links.get('shazam'), str) else None,
            'youtube': yt.get('url') if isinstance(yt.get('url'), str) else None,
            'duration': str(yt.get('duration') or '')[:20],
            'youtube_is_search_result': True}


def _remote_failure(status: int, payload: dict | None) -> ZoneFailure:
    if status == 403:
        return _failure('auth', status)
    if status == 429:
        return _failure('rate_limit', status)
    if status == 404:
        return _failure('no_match', status)
    if status == 503:
        return _failure('maintenance', status)
    if status in (500, 502, 504):
        # A 500 with an explicit conversion error is more actionable.
        if isinstance(payload, dict):
            check = _failure_from_message(' '.join(str(payload.get(k) or '') for k in ('msg','erro','error')), status=status)
            if check.code == 'conversion':
                return check
        return _failure('server', status)
    if status == 400:
        if isinstance(payload, dict):
            check = _failure_from_message(' '.join(str(payload.get(k) or '') for k in ('msg','erro','error')), status=status)
            if check.code == 'conversion':
                return check
        return _failure('bad_input', status)
    return _failure('bad_response', status)


async def recognize(*, key: str, audio: bytes | None = None,
                    filename: str = 'clip.m4a', url: str | None = None,
                    client: httpx.AsyncClient | None = None) -> dict:
    """POST to Zone Shazam with explicit failure semantics.

    No automatic POST retry on uncertain network outcomes, avoiding duplicate
    provider usage. A later clip can only be sent on a confirmed *no_match*.
    Client injection is used for bounded unit tests, never for user URLs.
    """
    if not url and not audio:
        raise ZoneFailure('No audio provided', code='bad_input')
    if audio and len(audio) > MAX_INPUT:
        raise ZoneFailure('Clip exceeds 20 MB', code='bad_input')
    if not isinstance(key, str) or not key.strip():
        raise _failure('auth')
    if url and not youtube_url(url):
        raise _failure('bad_input')

    async def _call(current: httpx.AsyncClient) -> dict:
        ext = Path(filename).suffix.lower()
        mime = {'.mp3':'audio/mpeg','.wav':'audio/wav','.ogg':'audio/ogg',
                '.m4a':'audio/mp4','.mp4':'video/mp4','.aac':'audio/aac'}.get(ext)
        if audio is not None and mime is None:
            raise _failure('bad_input')
        try:
            if audio is not None:
                response = await current.post(
                    SHAZAM, data={'apikey': key, 'url': ''},
                    files={'audio': (Path(filename).name, audio, mime)})
            else:
                response = await current.post(SHAZAM, json={'apikey': key, 'url': url})
        except httpx.TimeoutException:
            raise _failure('timeout') from None
        except (httpx.NetworkError, httpx.ProtocolError, httpx.TransportError):
            raise _failure('network') from None
        if len(response.content) > 128_000:
            raise _failure('bad_response', response.status_code)
        payload = None
        if response.content:
            try:
                payload = response.json()
            except (ValueError, UnicodeError):
                pass
        if response.status_code != 200:
            raise _remote_failure(response.status_code, payload if isinstance(payload, dict) else None)
        if not isinstance(payload, dict):
            raise _failure('bad_response', 200)
        return decode_shazam(payload)

    if client is not None:
        return await _call(client)
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(connect=12, write=25, read=63, pool=5),
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=1)) as current:
        return await _call(current)


async def random_tap() -> tuple[bytes, str]:
    async with httpx.AsyncClient(trust_env=False,follow_redirects=False,
             timeout=httpx.Timeout(connect=8,read=15,write=8,pool=3)) as client:
        try:
            response=await client.get(TAP)
            response.raise_for_status()
            data=response.json()
            url=((data.get('resultado') or {}).get('imagem') if isinstance(data,dict) else None)
            if not isinstance(data,dict) or data.get('status') is not True or not url:
                raise ZoneFailure('Tap media unavailable')
            return await download(client,url,cap=MAX_OUTPUT)
        except (httpx.HTTPError,ValueError):
            raise ZoneFailure('Tap provider unavailable') from None
