"""BEHANC Kordix text-to-speech adapter, no subprocess required.

Secrets are loaded from data/tts/kordix.json (0600) or an optional process
variable; they are never printed, serialized to logs or baked into the patch.
"""
from __future__ import annotations

import asyncio
import json
import threading
import logging
import time
import unicodedata
import os
from pathlib import Path
import re
import secrets
import shutil
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

LOG = logging.getLogger('behanc.tts')
API_URL = 'https://zone.api.br/api/tts-kordix'
AUDIO_HOST = 'cdn.zone.api.br'
# Confirmed ID 805 plus provider-documented character aliases. Availability
# depends on the Kordix catalog and language for each request.
DEFAULT_VOICE = '805'  # Backward-compatible config fallback; /tts chooses randomly
RANDOM_VOICES = ('805', 'goku', 'naruto', 'batman', 'mickey_mouse', 'optimus_prime')
_last_random_voice = None


def choose_random_voice(excluding=()):
    """Draw from the configured pool, without repeating the previous draw."""
    global _last_random_voice
    unavailable = set(excluding)
    eligible = [v for v in RANDOM_VOICES if v != _last_random_voice and v not in unavailable]
    if not eligible:
        eligible = [v for v in RANDOM_VOICES if v not in unavailable]
    if not eligible:
        raise KordixError('no_random_voice_available')
    voice = secrets.choice(eligible)
    _last_random_voice = voice
    return voice
MAX_INPUT = 65_536  # Retain old command admission limit
MAX_CHUNK = 650       # Keep GET request URLs bounded, including non-ASCII text
MAX_CHUNKS = 20      # Avoid hammering a paid external API
MAX_AUDIO = 24_000_000
MAX_PIECE_AUDIO = 5_000_000  # Prevent several huge blobs occupying RAM
ALLOWED_LANG = frozenset(('pt en es fr de it ru ja ko zh ar hi tr uk nl pl sv nb da fi '
                          'el he fa ur id ms vi th ta te bn sw ro cs hu sk bg hr sr '
                          'ca eu gl cy fil').split())


class KordixError(Exception):
    def __init__(self, code):
        self.code = re.sub('[^a-zA-Z0-9_]', '_', str(code))[:64]
        super().__init__(self.code)


def config_path(folder):
    return Path(folder) / 'kordix.json'


def read_settings(folder):
    path = config_path(folder)
    settings = {'voice': DEFAULT_VOICE, 'apikey': ''}
    if path.is_symlink():
        raise KordixError('config_symlink_rejected')
    if path.is_file():
        mode = path.stat().st_mode
        if mode & 0o077:
            raise KordixError('config_permissions_insecure')
        try:
            obj = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(obj, dict):
                raise ValueError('not_object')
            settings.update({k: str(obj[k]) for k in ('apikey', 'voice') if k in obj})
        except (ValueError, UnicodeError):
            raise KordixError('config_invalid') from None
    override = os.environ.get('BEHANC_KORDIX_API_KEY')
    if override:
        settings['apikey'] = override
    if not settings['apikey']:
        raise KordixError('api_key_not_configured')
    if not re.fullmatch(r'[A-Za-z0-9_\-]{8,256}', settings['apikey']):
        raise KordixError('api_key_format_invalid')
    return settings


def parse_choices(message_text, default_voice=DEFAULT_VOICE):
    """Bare /tts always chooses a new character and infers the reply language.

    Optional legacy overrides stay accepted for backward compatibility, but
    the default configured voice never locks the voice for an ordinary /tts.
    """
    import shlex
    raw = str(message_text or '')
    tail = raw.split(None, 1)[1] if len(raw.split(None, 1)) > 1 else ''
    try:
        args = shlex.split(tail)
    except ValueError:
        args = []
    voice, lang = None, 'auto'
    for token in args:
        if '=' not in token:
            if re.fullmatch(r'[0-9]{1,8}', token):
                voice = token
            continue
        k, v = token.split('=', 1)
        if k.lower() in ('voz', 'voice') and v and len(v) <= 80 and all(c.isprintable() for c in v):
            voice = v
        elif k.lower() in ('idioma', 'lang', 'language'):
            lang = canonical_language(v) if v.lower() != 'auto' else 'auto'
    return (voice or choose_random_voice()), lang


def canonical_language(value):
    code = str(value or '').strip().lower().replace('_', '-').split('-')[0]
    return code if code in ALLOWED_LANG else 'auto'


_LANGDETECT_LOCK = threading.Lock()

_WORDS = {
    'pt': {'eai','oi','olá','ola','como','vai','você','voce','está','esta','estou','estamos','obrigado','obrigada','boa','noite','dia','tudo','então','entao','não','nao','que','por','para','com','meu','minha','uma','um','gere','crie','escreva','frase','inglês','ingles','traduzir','traduza','pessoa','palavra','sobre','seu','sua','texto','fazer','quero','preciso'},
    'en': {'hello','hi','how','are','you','i','am','is','the','this','that','what','why','good','morning','thank','thanks','please','your','there','here','have','not','can'},
    'es': {'hola','cómo','como','estás','estas','gracias','buenos','buenas','días','dias','noche','usted','ustedes','qué','que','por','para','estoy','estamos','pero','tienes'},
    'fr': {'bonjour','salut','merci','vous','êtes','etes','comment','avec','pourquoi','est','une','des','dans','je','nous','pas','parce'},
    'it': {'ciao','grazie','buongiorno','come','stai','sono','perché','perche','questo','questa','della','buona','notte'},
    'de': {'hallo','danke','guten','morgen','wie','geht','ihnen','dein','meine','nicht','und','das','ist','eine','ich','du'},
}


def detect_language(text, hint='pt'):
    forced = canonical_language(hint)
    if not text.strip():
        return forced if forced != 'auto' else 'pt'
    # Strong script-level signals override a device's chosen interface language.
    for character in text:
        code = ord(character)
        if 0x3040 <= code <= 0x30ff: return 'ja'
        if 0xac00 <= code <= 0xd7af: return 'ko'
        if 0x0400 <= code <= 0x052f: return 'ru'
        if 0x0600 <= code <= 0x06ff: return 'ar'
        if 0x0900 <= code <= 0x097f: return 'hi'
        if 0x4e00 <= code <= 0x9fff: return 'zh'
    words = re.findall(r"[^\W\d_]+", text.lower(), flags=re.UNICODE)
    counts = {k: sum(w in dictionary for w in words) for k, dictionary in _WORDS.items()}
    top = sorted(counts.items(), key=lambda x: x[1], reverse=True)
    if top and top[0][1] >= 2 and (len(top) == 1 or top[0][1] > top[1][1]):
        return top[0][0]
    if len(words) >= 5:
        # BEHANC44_EVENT_LOOP_GUARD: language profiles may load only on workers.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            return forced if forced != 'auto' else 'pt'
        try:
            from langdetect import DetectorFactory, detect
            # Serialize shared detector initialization across worker threads.
            with _LANGDETECT_LOCK:
                DetectorFactory.seed = 0
                guess = canonical_language(detect(text))
            if guess != 'auto': return guess
        except Exception:
            pass
    if top and top[0][1] > 0 and (len(top) == 1 or top[0][1] > top[1][1]):
        return top[0][0]
    return forced if forced != 'auto' else 'pt'


def chunks(text, max_chars=MAX_CHUNK):
    """Preserves every character; chunks preferably at sentence/word boundaries."""
    text = text.strip()
    parts = []
    pos = 0
    while pos < len(text):
        end = min(pos + max_chars, len(text))
        if end < len(text):
            for delimiter in ('. ', '! ', '? ', '\n', ' '):
                ix = text.rfind(delimiter, pos + max_chars//2, end)
                if ix != -1:
                    end = ix + len(delimiter)
                    break
        if end <= pos:
            end = min(pos+max_chars, len(text))
        parts.append(text[pos:end]); pos=end
    if len(parts) > MAX_CHUNKS:
        raise KordixError('text_exceeds_provider_budget')
    return parts


class _TrustedRedirect(HTTPRedirectHandler):
    def __init__(self, hostname):
        self.hostname = hostname
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme != 'https' or parsed.hostname != self.hostname:
            raise KordixError('unexpected_redirect_host')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_limited(response, limit):
    value = response.read(limit+1)
    if len(value) > limit:
        raise KordixError('response_too_large')
    return value


def _http(host, url, max_bytes, timeout):
    # The key is in the request query because this provider offers GET only.
    # Standard-library urllib avoids default httpx INFO request-URL logging.
    opener = build_opener(_TrustedRedirect(host))
    try:
        request = Request(url, headers={'User-Agent': 'BEHANC-TTS/6.29.20',
                                        'Accept': 'application/json' if host == 'zone.api.br' else 'audio/mpeg,*/*;q=0.7',
                                        'Cache-Control':'no-store'})
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise KordixError('provider_http_'+str(response.status))
            return _read_limited(response,max_bytes)
    except HTTPError as exc:
        raise KordixError('provider_http_'+str(exc.code)) from None
    except (TimeoutError, URLError, OSError):
        raise KordixError('provider_network_failure') from None


def _download_piece(text, voice, language, apikey):
    query = urlencode({'text':text,'voice':voice,'language':language,'apikey':apikey})
    body = _http('zone.api.br', API_URL+'?'+query, 128_000, 25)
    try:
        obj = json.loads(body.decode('utf-8'))
        if not isinstance(obj,dict):raise ValueError('not_object')
    except (ValueError,UnicodeError):
        raise KordixError('provider_invalid_json') from None
    if obj.get('status') is not True:
        # Errors from external services may echo text/key: never include them.
        raise KordixError('provider_status_false')
    audio_url = obj.get('audio')
    if not isinstance(audio_url,str):
        raise KordixError('provider_audio_missing')
    parsed = urlsplit(audio_url)
    try:
        trusted = (parsed.scheme == 'https' and parsed.hostname == AUDIO_HOST and
                   not parsed.username and not parsed.password and parsed.port in (None,443))
    except ValueError:
        trusted = False
    if not trusted:
        raise KordixError('provider_audio_untrusted')
    if len(audio_url) > 2048:
        raise KordixError('provider_audio_url_oversized')
    blob = _http(AUDIO_HOST,audio_url,MAX_PIECE_AUDIO,35)
    if len(blob) < 256 or not (blob.startswith(b'ID3') or
                              (blob[0] == 0xff and (blob[1] & 0xe0) == 0xe0)):
        raise KordixError('provider_audio_not_mp3')
    return blob


async def _concat_audio(files, output):
    binary = shutil.which('ffmpeg')
    if not binary:
        raise KordixError('ffmpeg_missing_for_long_text')
    playlist = output.parent/'concat119.txt'
    # Filenames are always generated by us, no user paths or shell used.
    playlist.write_text(''.join(f"file '{path.name}'\n" for path in files), encoding='utf8')
    proc = await asyncio.create_subprocess_exec(binary,'-nostdin','-hide_banner','-loglevel','error',
                  '-y','-f','concat','-safe','0','-i',str(playlist),'-vn','-ac','1',
                  '-ar','48000','-c:a','libopus','-b:a','32k',str(output),
                  cwd=str(output.parent),stdout=asyncio.subprocess.DEVNULL,
                  stderr=asyncio.subprocess.DEVNULL,start_new_session=True)
    try:
        await asyncio.wait_for(proc.wait(),timeout=75)
    except asyncio.TimeoutError:
        if proc.returncode is None:
            proc.kill();await proc.wait()
        raise KordixError('ffmpeg_timeout') from None
    if proc.returncode != 0 or not output.is_file():
        raise KordixError('ffmpeg_concat_failed')


async def _get_chunk_with_retry(text, voice, language, apikey):
    """Retry network/provider transients at most once; never retry quota 403."""
    for attempt in range(2):
        try:
            return await asyncio.to_thread(_download_piece, text, voice, language, apikey)
        except KordixError as exc:
            if attempt or exc.code not in ('provider_http_500', 'provider_http_503',
                                           'provider_network_failure'):
                raise
            await asyncio.sleep(0.6)


async def synthesize(request, job_directory, data_folder):
    settings = read_settings(data_folder)
    # Convert decorative Unicode alphabets into readable characters while
    # keeping original accents and normal punctuation. Avoid synthesizing
    # invisible format controls as noise.
    text = unicodedata.normalize('NFKC', request.text)
    text = ''.join(c for c in text if c in '\n\t' or unicodedata.category(c) not in ('Cf', 'Cc'))
    text = re.sub(r'([!?.,])\1{2,}', r'\1', text).strip()
    if not text or len(text) > MAX_INPUT:
        raise KordixError('invalid_input')
    voice = request.voice or choose_random_voice()
    if len(voice) > 80 or not voice.strip():
        raise KordixError('invalid_voice')
    language = request.lang if request.lang != 'auto' else await asyncio.to_thread(detect_language, text, request.hint)
    if language not in ALLOWED_LANG:
        language = 'pt'
    folder = Path(job_directory)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    pieces = chunks(text)
    paths = [folder / f'part_{index:03d}.mp3' for index in range(len(pieces))]
    started = time.monotonic()

    # Establish a valid voice with the first part before parallelizing. Never
    # mix voices in one audio, even when the provider rejects a character.
    try:
        first = await _get_chunk_with_retry(pieces[0], voice, language, settings['apikey'])
    except KordixError as exc:
        if exc.code != 'provider_http_404' or voice not in RANDOM_VOICES:
            raise
        fallback = choose_random_voice(excluding=(voice,))
        first = await _get_chunk_with_retry(pieces[0], fallback, language, settings['apikey'])
        voice = fallback
    with paths[0].open('xb') as output:
        output.write(first)
    del first

    # Bound simultaneous Zone requests to protect PRoot RAM and the Telegram
    # event loop. A one-chunk text stays on the lowest-latency direct path.
    # Explicit one-request-at-a-time budget, regardless of old env flags.
    max_workers = 1
    slot = asyncio.Semaphore(max_workers)

    async def fetch_part(index):
        async with slot:
            body = await _get_chunk_with_retry(pieces[index], voice, language, settings['apikey'])
            with paths[index].open('xb') as out:
                out.write(body)

    tasks = [asyncio.create_task(fetch_part(i), name='behanc_tts_piece')
             for i in range(1, len(pieces))]
    try:
        if tasks:
            await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        raise
    LOG.info('tts synth_ready parts=%s seconds=%.2f parallel=%s',
             len(pieces), time.monotonic()-started, max_workers)
    if len(paths) == 1:
        output = folder / 'voice.mp3'
        paths[0].rename(output)
    else:
        output = folder / 'voice.ogg'
        await _concat_audio(paths, output)
    if not 256 <= output.stat().st_size <= MAX_AUDIO:
        raise KordixError('final_audio_invalid_size')
    return output, {'duration': None, 'providers': ['kordix'],
                    'language': language, 'voice': voice, 'parts': len(paths)}
