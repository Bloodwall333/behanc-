"""BEHANC welcome v6.27.96: dual Telegram join detection, bounded video pipeline.

A bot module, not an additional Telegram client. Never logs secrets or member photos.
"""
from __future__ import annotations
from bot.silent_core.welcome_caption import strip_video_caption as _behanc_strip_welcome_video_caption

import asyncio
from collections import defaultdict, OrderedDict
from contextlib import closing, asynccontextmanager
from functools import lru_cache
import hashlib
import io
import json
import logging
import unicodedata
import os
import re
import sqlite3
import struct
import time
import zlib
from pathlib import Path
from urllib.parse import urlsplit, urljoin

from PIL import Image, ImageOps, UnidentifiedImageError

import httpx
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import ChatMemberHandler, ChatJoinRequestHandler, CommandHandler, MessageHandler, filters
from .network_safety import public_client, public_https_url

LOG = logging.getLogger('media_guard.welcome96')


class ReusablePublicClients:
    """Reuse security-checked public HTTPS connections across quick joins.

    The underlying client remains the project's DNS-pinned public_client;
    no DNS, TLS, redirect or proxy protections are relaxed. Each idle pool
    is closed automatically; no additional bot instance or worker process.
    """
    def __init__(self):
        self.lock = asyncio.Lock()
        self.pools = {}
        self.ttl = env_int('MG_WELCOME_HTTP_IDLE_SECONDS', 19, 5, 120)
        self.opened = 0
        self.reused = 0

    @asynccontextmanager
    async def open(self, name, **options):
        async with self.lock:
            state = self.pools.get(name)
            if state is None:
                manager = public_client(**options)
                client = await manager.__aenter__()
                state = {'manager': manager, 'client': client,
                         'leases': 0, 'timer': None}
                self.pools[name] = state
                self.opened += 1
                LOG.info('WELCOME96 http_pool kind=%s action=open', name)
            else:
                self.reused += 1
                LOG.debug('WELCOME96 http_pool kind=%s action=reuse', name)
            if state['timer'] is not None:
                state['timer'].cancel()
                state['timer'] = None
            state['leases'] += 1
        try:
            yield state['client']
        finally:
            async with self.lock:
                state['leases'] -= 1
                if state['leases'] == 0 and self.pools.get(name) is state:
                    loop = asyncio.get_running_loop()
                    state['timer'] = loop.call_later(
                        self.ttl,
                        lambda: asyncio.create_task(self.expire(name, state)))

    async def expire(self, name, state):
        async with self.lock:
            if self.pools.get(name) is not state or state['leases']:
                return
            self.pools.pop(name, None)
            state['timer'] = None
        try:
            await state['manager'].__aexit__(None, None, None)
        except (OSError, RuntimeError, httpx.HTTPError) as exc:
            LOG.warning('WELCOME96 http_pool kind=%s close_error=%s',
                        name, type(exc).__name__)

    async def close_all(self):
        """Optional explicit cleanup; idle clients also close automatically."""
        async with self.lock:
            states = list(self.pools.values())
            self.pools.clear()
            for state in states:
                if state['timer'] is not None:
                    state['timer'].cancel()
        for state in states:
            # Run only after processing has stopped.
            await state['manager'].__aexit__(None, None, None)
API = 'https://zone.api.br/canvas/bemvindo2'
CDN = 'cdn.zone.api.br'
MAX_AVATAR = 3_000_000
MAX_VIDEO = 45_000_000


class APIFormatError(ValueError):
    """A safe, enumerable response-validation failure (no server body/PII)."""
    def __init__(self, code, status=0):
        if code not in {
            'json_too_large', 'non_json', 'no_object', 'status_false',
            'missing_video', 'video_not_string', 'video_url_invalid',
            'video_host_invalid', 'video_path_invalid', 'video_id_invalid',
            'request_value_error', 'number_invalid', 'image_not_jpeg', 'cdn_redirect_limit', 'cdn_redirect_missing',
            'cdn_hosts_config_invalid', 'cdn_non_mp4', 'cdn_video_too_large',
        }:
            code = 'response_invalid'
        self.code = code
        self.status = int(status or 0)
        super().__init__(code)


class CDNDownloadError(RuntimeError):
    """Safe HTTP code and failure category, without the signed CDN URL."""
    def __init__(self, status: int, code: str):
        self.status = int(status)
        self.code = str(code)
        super().__init__(f'{code}: HTTP {self.status}' if self.status else code)


def candidate_ready(task):
    """A successful, completed speculative download can outlive its request TTL."""
    if not task.done() or task.cancelled():
        return False
    try:
        return task.exception() is None and bool(task.result())
    except (RuntimeError, asyncio.CancelledError):
        return False


def response_meta(response):
    """Provider response metadata without echoing response bodies or URL secrets."""
    mime = str(response.headers.get('content-type', '')).split(';', 1)[0].strip().lower() if hasattr(response, 'headers') else ''
    return mime if mime in ('application/json','text/plain','text/html','application/problem+json') else 'other'


def permitted_cdn_hosts():
    """Only exact provider hostnames; optional explicit additional CDN hosts.

    Never accept wildcard, arbitrary suffix, IP literal or credentials.
    """
    hosts = {'cdn.zone.api.br', 'zone.api.br'}
    extra = os.environ.get('MG_WELCOME_EXTRA_CDN_HOSTS', '').strip()
    if extra:
        entries = [item.strip().lower() for item in extra.split(',') if item.strip()]
        if len(entries) > 6:
            raise APIFormatError('cdn_hosts_config_invalid')
        for host in entries:
            if (not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?', host)
                    or '..' in host or '.' not in host or host.startswith('xn--')):
                raise APIFormatError('cdn_hosts_config_invalid')
            hosts.add(host)
    return frozenset(hosts)


def cdn_url(url, status=0):
    """Validate provider URLs without guessing a single CDN route.

    The API's returned host is authoritative; the exact path is not a stable
    contract. Its bytes are additionally verified as MP4 after downloading.
    """
    if not isinstance(url, str) or not public_https_url(url):
        raise APIFormatError('video_url_invalid', status)
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').lower()
        if host not in permitted_cdn_hosts() or parts.port not in (None, 443):
            raise APIFormatError('video_host_invalid', status)
        if not parts.path.startswith('/') or parts.path == '/' or parts.fragment:
            raise APIFormatError('video_path_invalid', status)
        if any(segment in ('.', '..') for segment in parts.path.split('/')):
            raise APIFormatError('video_path_invalid', status)
    except (ValueError, UnicodeError) as exc:
        if isinstance(exc, APIFormatError):
            raise
        raise APIFormatError('video_url_invalid', status) from exc
    return url


def extract_video_url(payload, status):
    """Accept the API's actual media path on an explicitly trusted host."""
    if not isinstance(payload, dict):
        raise APIFormatError('no_object', status)
    if payload.get('status') is not True:
        raise APIRejected(status, 'status_false')
    video = payload.get('video')
    if video is None and isinstance(payload.get('data'), dict):
        video = payload['data'].get('video')
    if video is None:
        raise APIFormatError('missing_video', status)
    if isinstance(video, dict):
        video = video.get('url')
    if not isinstance(video, str):
        raise APIFormatError('video_not_string', status)
    # No path whitelist: the provider's own CDN may change its URL routing.
    return cdn_url(video, status)


class APIRejected(RuntimeError):
    def __init__(self, status, code=''):
        self.status = int(status)
        self.code = str(code)[:48]
        super().__init__(f'http_{self.status}' + (f':{self.code}' if self.code else ''))


def env_int(key, fallback, min_value, max_value):
    try:
        n = int(os.environ.get(key, str(fallback)))
    except (ValueError, TypeError):
        n = fallback
    return max(min_value, min(max_value, n))


def allowed_groups(service):
    raw = (os.getenv('MG_WELCOME_GROUP_IDS', '').strip() or
           os.getenv('MEDIAGUARD_ALLOWED_GROUP_IDS', '').strip() or
           str(getattr(getattr(getattr(service, 'voice', None), 'cfg', None), 'chat_id', '') or
               os.getenv('VOICE_CHAT_ID', '')).strip())
    items = [s for s in re.split(r'[,;\s]+', raw) if s]
    if not items or len(items) > 100 or any(not re.fullmatch(r'-\d{5,18}', item) for item in items):
        raise RuntimeError('WELCOME96 SAFE STOP: configure MG_WELCOME_GROUP_IDS with negative Telegram IDs')
    return frozenset(int(s) for s in items)


def label(value, limit=64):
    return re.sub(r'[\x00-\x1f\x7f]+', ' ', str(value or '')).strip()[:limit]


def name_of(user):
    """Restrict provider-facing name to printable text; prefer username if name unusable.

    Telegram permits arbitrary Unicode display names while the video renderer may
    require a limited printable set. This does not affect the Telegram caption.
    """
    raw = unicodedata.normalize('NFKC', str(getattr(user, 'full_name', '') or
                                         getattr(user, 'first_name', '') or ''))
    name = ''.join(c if (unicodedata.category(c)[0] in ('L','N','M') or
                         c in ' ._-' or c == ' ') else ' ' for c in raw)
    name = re.sub(r'\s+', ' ', name).strip(' ._-')[:46].strip()
    if name: return name
    username = getattr(user, 'username', '') or ''
    return username[:32] if re.fullmatch(r'[A-Za-z0-9_]{5,32}', username) else 'User'


def normalize_avatar(data):
    """Re-encode Telegram/JPEG/PNG profile photos to RGB JPEG without metadata.

    One consistent image format is sent in both automated joins and manual tests.
    The fallback is always a real JPEG, not a PNG rejected by some renderers.
    """
    try:
        with Image.open(io.BytesIO(data)) as original:
            original.verify()
        with Image.open(io.BytesIO(data)) as original:
            picture = ImageOps.exif_transpose(original)
            if picture.width > 4096 or picture.height > 4096 or picture.width <= 0 or picture.height <= 0:
                raise ValueError('invalid avatar dimensions')
            picture = picture.convert('RGB')
            picture.thumbnail((320, 320), Image.Resampling.LANCZOS)
            # The original placeholder is 192 px; real profiles may be 320 px.
            # Normalize both to a renderer-friendly >=320 px square where possible.
            if picture.width < 320 or picture.height < 320:
                picture = ImageOps.fit(picture, (320, 320), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            picture.save(output, 'JPEG', quality=84, optimize=True, progressive=False)
            contents = output.getvalue()
            if not (64 <= len(contents) <= 300_000 and contents.startswith(b'\xff\xd8\xff')):
                raise ValueError('invalid JPEG output')
            return contents
    except (UnidentifiedImageError, ValueError, OSError, Image.DecompressionBombError) as exc:
        # Strictly use an internal placeholder; never send an invalid file.
        LOG.warning('WELCOME96 avatar_normalization_fallback reason=%s', type(exc).__name__)
        if data == placeholder():
            raise RuntimeError('WELCOME96: bundled placeholder is not a valid image') from exc
        return normalize_avatar(placeholder())


@lru_cache(maxsize=1)
def fallback_jpeg():
    return normalize_avatar(placeholder())


def error_category(response):
    """Classify provider error using *whole terms*, never name inside filename.

    The 400 response might relate to the submitted image, member name, or
    another field. Its raw body is not logged because it might echo PII.
    """
    try:
        payload = response.json()
    except (ValueError, UnicodeError, TypeError):
        return 'unclassified'
    if not isinstance(payload, dict):
        return 'unclassified'
    fields = ('message', 'mensagem', 'error', 'detail', 'details', 'code', 'errors')
    words = ' '.join(str(payload.get(k, ''))[:220].lower() for k in fields)
    # Filename is evidence about the image, not the person's *name*.
    patterns = (
        (r'\b(?:imagem|image|foto|avatar|arquivo|upload|file|filename|mimetype|mime|jpeg|jpg|png)\b', 'image_validation'),
        (r'\b(?:nome|name|texto|text|caractere|character|font|fonte)\b', 'name_validation'),
        (r'\b(?:numero|número|num|member|number)\b', 'number_validation'),
        (r'\b(?:titulo|título|title)\b', 'title_validation'),
        (r'\b(?:payload|field|campo|parâmetro|parameter|required)\b', 'fields_validation'),
        (r'\b(?:limite|quota|limit|rate)\b', 'quota_validation'),
    )
    for regex, code in patterns:
        if re.search(regex, words, re.UNICODE):
            return code
    return 'unclassified'


def fallback_provider_name(user):
    """ASCII fallback, preserving the real username whenever available.

    Renderers may not have fonts for Telegram's arbitrary Unicode names.
    The caption still uses the exact @username; this changes only API 'nome'.
    """
    username = str(getattr(user, 'username', '') or '')
    if re.fullmatch(r'[A-Za-z0-9_]{5,32}', username):
        return username
    display = name_of(user)
    plain = unicodedata.normalize('NFKD', display).encode('ascii', 'ignore').decode('ascii')
    plain = re.sub(r'[^A-Za-z0-9 _.-]+', ' ', plain)
    plain = re.sub(r'\s+', ' ', plain).strip(' ._-')[:40].strip()
    return plain if len(plain) >= 2 else 'Membro'


def text_needs_fallback(text):
    """Heuristic used only after a definitive 400, not for network failures."""
    return any(ord(c) > 127 or unicodedata.category(c) in ('Mn', 'Me', 'Cf') for c in text)


def caption_of(user):
    username = getattr(user, 'username', None)
    return (f'@{username}' if username and re.fullmatch(r'[A-Za-z0-9_]{5,32}', username)
            else name_of(user)) + ' welcome _<'


def video_fingerprint(chat, user, member_num, avatar):
    # Include user id to avoid deduplicating different members using the same
    # placeholder photograph and/or name. No raw PII is persisted.
    chosen_name = name_of(user)
    if text_needs_fallback(chosen_name):
        chosen_name = fallback_provider_name(user)
    basis = json.dumps([1, int(chat.id), int(user.id), int(member_num),
                        chosen_name, title_of(chat), hashlib.sha256(avatar).hexdigest()],
                       ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(basis).hexdigest()


def stale_file_id_error(error):
    reason = str(error).lower()
    return any(term in reason for term in (
        'wrong file identifier', 'wrong file_id', 'invalid file_id',
        'file identifier is invalid', 'file reference expired',
        'file reference is invalid'))


def title_of(chat):
    mode = os.environ.get('MG_WELCOME_TITLE_MODE', 'group').strip().lower()
    if mode == 'empty':
        return ''
    if mode == 'custom':
        return label(os.getenv('MG_WELCOME_CUSTOM_TITLE', ''), 70)
    return label(getattr(chat, 'title', ''), 70)


def active(member):
    status = str(getattr(member, 'status', '')).lower()
    return status in ('member', 'administrator', 'creator', 'owner') or (
        status == 'restricted' and bool(getattr(member, 'is_member', False)))


def joined(change):
    return active(change.new_chat_member) and not active(change.old_chat_member)


@lru_cache(maxsize=1)
def placeholder():
    # Real PNG fallback without third-party imaging dependencies.
    w = h = 192
    rows = []
    for y in range(h):
        row = bytearray()
        for x in range(w):
            face = ((x-96)/53)**2 + ((y-70)/51)**2 < 1
            body = ((x-96)/79)**2 + ((y-197)/73)**2 < 1
            c = 173 if face or body else 34
            row.extend((c,c,c))
        rows.append(b'\0' + bytes(row))
    def chunk(kind, data):
        return struct.pack('>I',len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind+data)&0xffffffff)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR',struct.pack('>IIBBBBB',w,h,8,2,0,0,0)) + chunk(b'IDAT',zlib.compress(b''.join(rows))) + chunk(b'IEND',b'')


def db_op(db_path, operation, *args):
    with closing(sqlite3.connect(db_path, timeout=12)) as conn:
        with conn:
            conn.execute('PRAGMA busy_timeout=12000')
            conn.execute('''CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, chat_id INTEGER, user_id INTEGER,
                phase TEXT, created_at INTEGER, detail TEXT DEFAULT '')''')
            conn.execute('''CREATE TABLE IF NOT EXISTS recent (
                chat_id INTEGER, user_id INTEGER, received_at INTEGER,
                PRIMARY KEY(chat_id,user_id))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS sent (
                chat_id INTEGER, message_id INTEGER, state TEXT, created_at INTEGER,
                PRIMARY KEY(chat_id,message_id))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS video_cache (
                chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                fingerprint TEXT NOT NULL, file_id TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY(chat_id,user_id,fingerprint))''')
            if operation == 'init':
                return
            if operation == 'cache_get':
                chat_id, user_id, fingerprint, now, ttl = args
                if ttl <= 0: return None
                row = conn.execute('SELECT file_id, created_at FROM video_cache WHERE '
                                   'chat_id=? AND user_id=? AND fingerprint=?',
                                   (chat_id,user_id,fingerprint)).fetchone()
                if row and now - row[1] <= ttl: return row[0]
                return None
            if operation == 'cache_put':
                chat_id, user_id, fingerprint, file_id, now = args
                if not (isinstance(file_id,str) and 10 <= len(file_id) <= 512 and
                        re.fullmatch(r'[A-Za-z0-9_=-]+', file_id)):
                    return False
                conn.execute('INSERT OR REPLACE INTO video_cache VALUES (?,?,?,?,?)',
                             (chat_id,user_id,fingerprint,file_id,now))
                conn.execute('DELETE FROM video_cache WHERE created_at < ?', (now - 172800,))
                conn.execute('''DELETE FROM video_cache WHERE rowid IN
                    (SELECT rowid FROM video_cache ORDER BY created_at DESC LIMIT -1 OFFSET 512)''')
                return True
            if operation == 'cache_evict':
                chat_id, user_id, fingerprint = args
                conn.execute('DELETE FROM video_cache WHERE chat_id=? AND user_id=? AND fingerprint=?',
                             (chat_id,user_id,fingerprint))
                return
            if operation == 'leave':
                conn.execute('DELETE FROM recent WHERE chat_id=? AND user_id=?',args)
                return
            if operation == 'claim':
                # Concurrent service/chat_member callbacks can read the same
                # missing 'recent' row. BEGIN IMMEDIATE serializes read+claim
                # across SQLite connections, preserving cross-source dedup.
                conn.execute('BEGIN IMMEDIATE')
                key, chat_id, user_id, time_now, window = args
                existed = conn.execute('SELECT phase FROM events WHERE id=?',(key,)).fetchone()
                if existed: return False, 'event_duplicated'
                latest = conn.execute('SELECT received_at FROM recent WHERE chat_id=? AND user_id=?', (chat_id,user_id)).fetchone()
                if latest and time_now - latest[0] <= window:
                    conn.execute('INSERT INTO events VALUES (?,?,?,?,?,?)', (key,chat_id,user_id,'duplicate',time_now,'cross_source'))
                    return False,'cross_source'
                conn.execute('INSERT INTO events VALUES (?,?,?,?,?,?)',(key,chat_id,user_id,'processing',time_now,''))
                conn.execute('INSERT OR REPLACE INTO recent VALUES (?,?,?)',(chat_id,user_id,time_now))
                # Old metadata is bounded; currently pending events are retained.
                conn.execute('''DELETE FROM events WHERE id IN (
                    SELECT id FROM events WHERE phase IN ('sent','failed','duplicate','uncertain')
                    ORDER BY created_at DESC LIMIT -1 OFFSET 12000)''')
                return True, 'claimed'
            if operation == 'phase':
                key, phase, detail = args
                conn.execute('UPDATE events SET phase=?,detail=? WHERE id=?',(phase,str(detail)[:120],key))
                return
            if operation == 'sent':
                (chat_id,) = args
                return [r[0] for r in conn.execute('SELECT message_id FROM sent WHERE chat_id=? AND state=? ORDER BY message_id',(chat_id,'pending'))]
            if operation == 'record_sent':
                key, chat_id, message_id = args
                conn.execute('INSERT OR IGNORE INTO sent VALUES (?,?,?,?)',(chat_id,message_id,'pending',int(time.time())))
                conn.execute('UPDATE events SET phase=? WHERE id=?',('sent',key))
                return
            if operation == 'deleted':
                chat_id,message_id = args
                conn.execute('UPDATE sent SET state=? WHERE chat_id=? AND message_id=?',('deleted',chat_id,message_id))
                return
            raise ValueError('Invalid welcome operation')


class Welcome96:
    def __init__(self, service, allowlist):
        self.service = service
        self.static_allowed = frozenset(allowlist)
        self.allowed = set(allowlist)
        self._db_allowed = set()
        self._guard_contributed = set()
        self._guard_base = None
        self._auth_lock = asyncio.Lock()
        self._auth_refresh_at = 0.0
        self.db = Path(service.config.data_dir) / 'welcome_v62784.sqlite3'
        self.locks = defaultdict(asyncio.Lock)
        self.waiting = defaultdict(int)
        self.max_waiting = env_int('MG_WELCOME_MAX_QUEUE',64,4,200)
        self.dedup_seconds = env_int('MG_WELCOME_DEDUP_SECONDS',25,5,120)
        self.api_timeout = env_int('MG_WELCOME_API_TIMEOUT',42,12,90)
        self.file_cache_ttl = env_int('MG_WELCOME_FILE_ID_CACHE_TTL', 86400, 0, 172800)
        self.video_timeout = env_int('MG_WELCOME_VIDEO_TIMEOUT',35,12,90)
        self.enabled = os.getenv('MG_WELCOME_ENABLED','1').strip().lower() not in ('0','off','false','no')
        # API/CDN jobs may run in parallel; only publish and delete are ordered.
        self.api_slots = asyncio.Semaphore(env_int('MG_WELCOME_RENDER_CONCURRENCY', 3, 1, 4))
        self.cdn_slots = asyncio.Semaphore(env_int('MG_WELCOME_CDN_CONCURRENCY', 2, 1, 4))
        # A prepared MP4 may be as large as MAX_VIDEO. Bound in-flight
        # render+download+pending-publication jobs, not just HTTP requests.
        # Default 2 allows overlap without retaining 64 x 45MB in memory.
        self.pipeline_slots = asyncio.Semaphore(env_int('MG_WELCOME_PIPELINE_CONCURRENCY', 2, 1, 3))
        self.sequence = defaultdict(int)
        self.next_to_publish = defaultdict(lambda: 1)
        self.finished = defaultdict(set)
        self.turn_conditions = defaultdict(asyncio.Condition)
        # Bounded in-RAM avatar cache: avoid repeated Telegram getFile on quick re-joins.
        self.http_pool = ReusablePublicClients()
        self.avatar_inflight = {}
        self.prefetch_slots = asyncio.Semaphore(env_int('MG_WELCOME_AVATAR_PREFETCH_CONCURRENCY', 2, 1, 3))
        # Optional early rendering for pending join approvals. Disabled by
        # default: it uploads the requester's avatar to Zone before admission
        # and may consume external service quota for rejected requests.
        self.prerender_enabled = os.getenv('MG_WELCOME_PRERENDER_PENDING', '0').strip().lower() in ('1','true','yes','on')
        self.prerender_wait = env_int('MG_WELCOME_PRERENDER_WAIT_SECONDS', 12, 2, 20)
        # In-progress speculative tasks must finish quickly. Successfully
        # downloaded candidate MP4s can be held for an overnight approval.
        # At most three groups x two 5 MB MP4s (bounded by existing limits).
        self.prerender_ttl = env_int('MG_WELCOME_PRERENDER_TTL', 180, 30, 600)
        self.prerender_ready_ttl = env_int('MG_WELCOME_PRERENDER_READY_TTL', 43200, 180, 86400)
        self.prerender_jobs = {}
        self.join_requests_seen = 0
        self.join_requests_eligible = 0
        self.join_requests_blocked = defaultdict(int)
        self.prerender_reserved = set()
        self.prerender_slots = asyncio.Semaphore(2)
        # Each approval may prepare only the observed count and count+1.
        # At most two 5MB videos per group; speculative work remains opt-in.
        self.prerender_neighbors = env_int('MG_WELCOME_PRERENDER_CANDIDATES', 2, 1, 2)
        # Bound both global memory and simultaneous pending requests per group.
        self.prerender_group_limit = env_int('MG_WELCOME_PRERENDER_MAX_GROUPS', 3, 1, 8)
        self.prerender_per_group_limit = env_int('MG_WELCOME_PRERENDER_MAX_PENDING_PER_GROUP', 2, 1, 3)
        self.avatar_cache = OrderedDict()
        self.avatar_cache_bytes = 0
        self.avatar_cache_limit = env_int('MG_WELCOME_AVATAR_CACHE_BYTES', 4_000_000, 250_000, 12_000_000)
        self.avatar_cache_ttl = env_int('MG_WELCOME_AVATAR_CACHE_TTL', 180, 20, 900)
        mode = os.getenv('MG_WELCOME_SEND_MODE', 'upload').strip().lower()
        if mode not in ('auto', 'upload'):
            raise RuntimeError('WELCOME96 SAFE STOP: MG_WELCOME_SEND_MODE must be auto or upload')
        # Previous live logs show Telegram rejecting the Zone CDN URL, costing >2 seconds.
        # Skip this known unsuccessful request by default; auto remains opt-in.
        self.send_mode = mode

    @staticmethod
    def owner_id():
        from .handlers import OWNER_ID
        return int(OWNER_ID)

    async def refresh_permissions(self, force=False):
        """Fetch grants from the existing central BEHANC SQLite, not a second ACL.

        A valid grant is an ACTIVE group row explicitly bound to the bot owner.
        Reading is bounded and cached for 10 seconds. No tables are migrated.
        """
        now = time.monotonic()
        if not force and now < self._auth_refresh_at:
            return
        async with self._auth_lock:
            if not force and time.monotonic() < self._auth_refresh_at:
                return
            rows = await self.service.db.query(
                'SELECT g.chat_id FROM groups AS g JOIN bindings AS b '
                'ON b.chat_id=g.chat_id WHERE g.active=1 AND b.user_id=? '
                'ORDER BY g.updated_at DESC LIMIT 150', (self.owner_id(),))
            updated = {int(row['chat_id']) for row in rows
                       if isinstance(row.get('chat_id'), int) and int(row['chat_id']) < 0}
            self._db_allowed = updated
            self.allowed = set(self.static_allowed) | updated
            guard = getattr(self.service, 'group_guard', None)
            if guard is not None:
                # Never revoke an unrelated guard's own allowlist entries.
                if self._guard_base is None:
                    self._guard_base = frozenset(guard.allowed)
                current = (set(guard.allowed) - self._guard_contributed)
                current.update(self._guard_base)
                current.update(updated)
                guard.allowed = frozenset(current)
                self._guard_contributed = set(updated)
            self._auth_refresh_at = time.monotonic() + 10
            LOG.info('WELCOME96 permission_sync static=%s dynamic=%s',
                     len(self.static_allowed), len(updated))

    async def authorized(self, chat_id):
        if chat_id in self.static_allowed:
            return True
        if getattr(self.service, 'db', None) is None:
            # No central authorization database: never enable unknown groups.
            return False
        try:
            await self.refresh_permissions()
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            # On a DB error, fail closed for unknown groups. Already-loaded
            # dynamic authorizations are not silently revoked.
            LOG.warning('WELCOME96 permission_lookup_failed kind=%s',type(exc).__name__)
        return chat_id in self.allowed

    async def grant_from_owner_dm(self, update, context, *, silent=False):
        """Support /p -100... in the owner's DM, integrating existing BEHANC DB.

        If another module owns /p, we run only a silent observer AFTER it.
        All grants require that the bot is a group admin with delete rights.
        No third-party private DM may register a group.
        """
        message = getattr(update, 'effective_message', None)
        chat = getattr(update, 'effective_chat', None)
        actor = getattr(update, 'effective_user', None)
        if (not chat or chat.type != 'private' or not actor or
                int(actor.id) != self.owner_id()):
            return
        args = getattr(context,'args',None) or []
        if len(args) != 1 or not re.fullmatch(r'-[0-9]{5,18}', str(args[0])):
            if not silent and message:
                await context.bot.send_message(chat.id, 'Uso: /p -1001234567890')
            return
        target = int(args[0])
        try:
            group, member = await asyncio.gather(
                context.bot.get_chat(target),
                context.bot.get_chat_member(target, context.bot.id))
            if group.type not in ('group','supergroup'):
                raise ValueError('only_groups')
            if (str(member.status) not in ('administrator','creator','owner') or
                    not getattr(member, 'can_delete_messages', False)):
                raise PermissionError('bot_requires_admin_delete_messages')
            await self.service.db.ensure_group(target, group.title or '', self.owner_id())
            await self.refresh_permissions(force=True)
            if target not in self.allowed:
                raise RuntimeError('grant_not_visible')
        except (TelegramError, RuntimeError, OSError, ValueError, PermissionError) as exc:
            LOG.warning('WELCOME96 p_rejected chat=%s reason=%s',target,type(exc).__name__)
            if not silent:
                await context.bot.send_message(chat.id,
                    'Permissão não aplicada. Confira ID e privilégios de administrador/exclusão do bot.')
            return
        LOG.info('WELCOME96 p_granted chat=%s mode=%s',target,
                 'existing_command' if silent else 'native_command')
        if not silent:
            await context.bot.send_message(chat.id,
                f'Grupo {target} autorizado. Boas-vindas ativas no BEHANC.')

    async def command_p(self, update, context):
        await self.grant_from_owner_dm(update,context,silent=False)

    async def observe_p(self, update, context):
        await self.grant_from_owner_dm(update,context,silent=True)

    async def store(self, operation, *args):
        return await asyncio.to_thread(db_op, str(self.db),operation,*args)

    async def avatar(self, user):
        """Cache successful photos briefly, bounded by bytes and LRU entries."""
        user_id = int(user.id)
        now = time.monotonic()
        cached = self.avatar_cache.get(user_id)
        if cached is not None:
            expiry, contents = cached
            if expiry > now:
                self.avatar_cache.move_to_end(user_id)
                LOG.info('WELCOME96 avatar_cache_hit=1')
                return contents
            self.avatar_cache_bytes -= len(contents)
            del self.avatar_cache[user_id]
        pending = self.avatar_inflight.get(user_id)
        if pending is None:
            async def prepare():
                original = await self._avatar_uncached(user)
                return await asyncio.to_thread(normalize_avatar, original)
            pending = asyncio.create_task(prepare(), name='welcome96_avatar')
            self.avatar_inflight[user_id] = pending
            def settle(done):
                if self.avatar_inflight.get(user_id) is done:
                    del self.avatar_inflight[user_id]
                # A requesting task may have been cancelled during shutdown.
                # Consume the exception if nobody remains to await this task;
                # awaiting clients still receive the original exception.
                if not done.cancelled():
                    done.exception()
            pending.add_done_callback(settle)
        try:
            image = await asyncio.shield(pending)
        finally:
            if pending.done() and self.avatar_inflight.get(user_id) is pending:
                del self.avatar_inflight[user_id]
        if 0 < len(image) <= 512_000 and len(image) <= self.avatar_cache_limit:
            ttl = 30 if image == fallback_jpeg() else self.avatar_cache_ttl
            previous = self.avatar_cache.pop(user_id, None)
            if previous:
                self.avatar_cache_bytes -= len(previous[1])
            self.avatar_cache[user_id] = (now + ttl, image)
            self.avatar_cache_bytes += len(image)
            while (len(self.avatar_cache) > 32 or
                   self.avatar_cache_bytes > self.avatar_cache_limit):
                _, (_, discarded) = self.avatar_cache.popitem(last=False)
                self.avatar_cache_bytes -= len(discarded)
        return image

    async def _avatar_uncached(self, user):
        try:
            photos = await asyncio.wait_for(self.service.bot.get_user_profile_photos(user.id,limit=1),12)
            if not photos.photos: return placeholder()
            entry = photos.photos[0][-1]
            if entry.file_size and entry.file_size > MAX_AVATAR: return placeholder()
            media_file = await asyncio.wait_for(self.service.bot.get_file(entry.file_id),12)
            if media_file.file_size and media_file.file_size > MAX_AVATAR: return placeholder()
            data = bytes(await asyncio.wait_for(media_file.download_as_bytearray(),18))
            return data if 0 < len(data) <= MAX_AVATAR and (data.startswith(b'\xff\xd8\xff') or data.startswith(b'\x89PNG\r\n\x1a\n')) else placeholder()
        except (TelegramError, asyncio.TimeoutError, ValueError, OSError, TypeError) as exc:
            LOG.warning('WELCOME96 stage=avatar fallback=yes reason=%s',type(exc).__name__)
            return placeholder()

    @staticmethod
    def api_error(response):
        """Expose only HTTP status and a bounded, non-sensitive provider error code."""
        status = int(response.status_code)
        code = ''
        try:
            payload = response.json()
            if isinstance(payload, dict):
                for key in ('code', 'error_code', 'statusCode', 'error'):
                    candidate = payload.get(key)
                    if isinstance(candidate, (int, str)) and not isinstance(candidate, bool):
                        candidate = str(candidate).strip()
                        if re.fullmatch(r'[A-Za-z0-9_.-]{1,48}', candidate):
                            code = candidate
                            break
        except (ValueError, TypeError, UnicodeError):
            pass
        return APIRejected(status, code)

    async def api_video_url(self, user, member_num, group, avatar):
        """POST only the documented flat multipart schema.

        A single bounded fallback is allowed for a definitive 400/422 about
        a non-renderable display name; never retry a timeout, 200, 429, 5xx.
        """
        original_name = name_of(user)
        alternative = fallback_provider_name(user)
        # Live trace: non-ASCII input was rejected with HTTP 400; its ASCII
        # username variant returned HTTP 200. Avoid a redundant remote render.
        # A real Telegram caption is still rendered from the user's username.
        primary = alternative if text_needs_fallback(original_name) else original_name
        if primary != original_name:
            LOG.info('WELCOME96 fast_name_normalized=1 original_nonascii=1')
        fields = {'nome': primary, 'num': str(member_num), 'titulo': title_of(group)}
        if not re.fullmatch(r'[1-9][0-9]{0,8}', fields['num']):
            raise APIFormatError('number_invalid')
        if not avatar.startswith(b'\xff\xd8\xff'):
            raise APIFormatError('image_not_jpeg')
        fallback_avatar = avatar == fallback_jpeg()
        # No raw names or server error bodies in logs.
        LOG.info('WELCOME96 api_request avatar=jpeg bytes=%s avatar_fallback=%s '
                 'name_chars=%s name_nonascii=%s number_digits=%s title_chars=%s',
                 len(avatar), int(fallback_avatar), len(primary), int(text_needs_fallback(primary)),
                 len(fields['num']), len(fields['titulo']))
        async with self.http_pool.open('api', timeout=httpx.Timeout(self.api_timeout, connect=10),
                                 allow_compressed=True, max_redirects=0,
                                 headers={'Accept': 'application/json',
                                          'User-Agent': 'BEHANC-Welcome/6.27.89'}) as client:
            for attempt in range(2):
                try:
                    response = await client.post(
                        API, data=fields,
                        files={'image': ('avatar.jpg', avatar, 'image/jpeg')})
                except ValueError as exc:
                    raise APIFormatError('request_value_error') from exc
                status = int(response.status_code)
                LOG.info('WELCOME96 api_response http_status=%s content_type=%s '
                         'schema=flat bytes=%s attempt=%s', status,
                         response_meta(response), min(len(response.content), 100000), attempt + 1)
                if not 200 <= status < 300:
                    detail = error_category(response)
                    code = self.api_error(response).code or detail
                    LOG.warning('WELCOME96 api_rejected http_status=%s category=%s '
                                'avatar_fallback=%s attempt=%s',
                                status, detail, int(fallback_avatar), attempt + 1)
                    # Names may contain unsupported scripts, invisible marks or
                    # styled Unicode. Only reattempt when a *completed* request
                    # confirms validation trouble and a distinct safe name exists.
                    can_retry = (attempt == 0 and status in (400, 422)
                                 and alternative != primary and
                                 (detail == 'name_validation' or
                                  code.lower() in ('invalid_name', 'name_validation', 'nome_invalido') or
                                  (detail == 'unclassified' and text_needs_fallback(primary))))
                    if can_retry:
                        fields = {**fields, 'nome': alternative}
                        LOG.info('WELCOME96 name_fallback original_nonascii=%s '
                                 'fallback=username_or_ascii attempt=2', int(text_needs_fallback(primary)))
                        continue
                    raise APIRejected(status, code)
                if len(response.content) > 65536:
                    raise APIFormatError('json_too_large', status)
                try:
                    payload = response.json()
                except (ValueError, UnicodeError) as exc:
                    raise APIFormatError('non_json', status) from exc
                if isinstance(payload, dict) and payload.get('status') is not True:
                    error = self.api_error(response)
                    raise APIRejected(status, error.code or error_category(response) or 'status_false')
                url = extract_video_url(payload, status)
                LOG.info('WELCOME96 api_ok schema=flat http_status=%s attempt=%s', status, attempt + 1)
                return url
        raise APIRejected(400, 'name_fallback_exhausted')

    async def _fetch_video_once(self, url):
        """One validated HTTPS download. Never logs a signed CDN URL."""
        current = cdn_url(url)
        async with self.http_pool.open('cdn', timeout=httpx.Timeout(self.video_timeout, connect=10),
                                 max_redirects=0) as client:
            for hop in range(4):
                async with client.stream('GET', current) as response:
                    status = int(response.status_code)
                    if status in (301, 302, 303, 307, 308):
                        if hop >= 3:
                            raise APIFormatError('cdn_redirect_limit')
                        location = response.headers.get('location', '')
                        if not location:
                            raise APIFormatError('cdn_redirect_missing')
                        destination = urljoin(current, location)
                        current = cdn_url(destination)
                        LOG.info('WELCOME96 cdn_redirect hop=%s host=%s',
                                 hop + 1, urlsplit(current).hostname)
                        continue
                    if not 200 <= status < 300:
                        # HTTP 404 may be a CDN propagation race just after
                        # generation. 401/403/410 are not retried blindly.
                        code = ('not_ready' if status == 404 else
                                'gone' if status == 410 else
                                'access_denied' if status in (401, 403) else
                                'rate_limited' if status == 429 else
                                'upstream_error' if status >= 500 else
                                'http_rejected')
                        LOG.warning('WELCOME96 cdn_response http_status=%s category=%s',status,code)
                        raise CDNDownloadError(status, code)
                    try:
                        declared = int(response.headers.get('content-length', '0') or '0')
                    except ValueError:
                        declared = 0
                    if declared > MAX_VIDEO:
                        raise APIFormatError('cdn_video_too_large')
                    raw = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=131072):
                        if len(raw) + len(chunk) > MAX_VIDEO:
                            raise APIFormatError('cdn_video_too_large')
                        raw.extend(chunk)
                    if len(raw) < 16 or raw[4:8] != b'ftyp':
                        raise APIFormatError('cdn_non_mp4')
                    LOG.info('WELCOME96 cdn_ok bytes=%s redirects=%s',len(raw),hop)
                    return bytes(raw)
        raise APIFormatError('cdn_redirect_limit')

    async def fetch_video(self, url):
        """Retry *only GET* on transient CDN conditions, within a strict budget.

        Never regenerate a video or retry Telegram send on ambiguous outcomes.
        Terminal access errors fail with their HTTP status for diagnosis.
        """
        url = cdn_url(url)
        attempts = env_int('MG_WELCOME_CDN_GET_ATTEMPTS', 3, 1, 4)
        for attempt in range(attempts):
            try:
                return await self._fetch_video_once(url)
            except CDNDownloadError as exc:
                recoverable = exc.status in (404, 408, 425, 500, 502, 503, 504)
                # 429 must honor potentially long Retry-After. Do not hammer
                # an external provider whose quota is exhausted.
                if not recoverable or attempt + 1 >= attempts:
                    raise
                delay = min(1.2, 0.4 * (2 ** attempt))
                LOG.info('WELCOME96 cdn_get_retry http_status=%s attempt=%s delay_ms=%s',
                         exc.status,attempt + 2,round(delay*1000))
                await asyncio.sleep(delay)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                    httpx.ReadError, httpx.RemoteProtocolError) as exc:
                if attempt + 1 >= attempts:
                    raise
                delay = min(1.2, 0.4 * (2 ** attempt))
                LOG.info('WELCOME96 cdn_get_retry reason=%s attempt=%s delay_ms=%s',
                         type(exc).__name__,attempt + 2,round(delay*1000))
                await asyncio.sleep(delay)
        raise RuntimeError('CDN GET retry exhausted')

    @staticmethod
    def direct_url_rejection(error):
        """Fallback only for explicit Telegram rejection of a URL media source.

        Do not treat timeouts, permissions, invalid chat IDs or 429 as rejection.
        """
        reason = str(error).lower()
        return any(marker in reason for marker in (
            'failed to get http url content',
            'failed to get http url',
            'wrong file identifier/http url specified',
            'wrong file identifier or http url specified',
            'wrong type of the web page content',
            'wrong type of web page content',
            'url host is empty',
            'file must be non-empty',
            'failed to fetch video',
        ))

    async def deliver_video(self, context, chat, user, thread, url, stage):
        """Try server-side URL fetch first; upload only after *definite* URL rejection.

        A timeout while sending may mean Telegram already published the video.
        Never retry uncertain results.
        """
        url = cdn_url(url)
        common = dict(chat_id=chat.id, caption=caption_of(user),
                      supports_streaming=True, connect_timeout=12,
                      pool_timeout=20, message_thread_id=thread)
        if self.send_mode == 'auto':
            stage[0] = 'telegram_send'
            try:
                posted = await _behanc_strip_welcome_video_caption(context.bot.send_video)(
                    video=url, read_timeout=45, write_timeout=45, **common)
                LOG.info('WELCOME96 send_mode=direct_url group=%s', chat.id)
                return posted, 'direct_url', 0
            except BadRequest as exc:
                if not self.direct_url_rejection(exc):
                    raise
                LOG.info('WELCOME96 direct_url_rejected group=%s fallback=upload reason=BadRequest',chat.id)
        stage[0] = 'cdn_download'
        start = time.monotonic()
        binary = await self.fetch_video(url)
        download_ms = round((time.monotonic() - start) * 1000)
        stage[0] = 'telegram_send'
        stream = io.BytesIO(binary)
        stream.name = 'welcome.mp4'
        posted = await _behanc_strip_welcome_video_caption(context.bot.send_video)(
            video=stream, read_timeout=50, write_timeout=100, **common)
        LOG.info('WELCOME96 send_mode=upload group=%s bytes=%s cdn_ms=%s',chat.id,len(binary),download_ms)
        return posted, 'upload', download_ms

    async def member_number(self, context, chat_id):
        # Telegram currently exposes a member count, not an immutable join ordinal.
        for attempt in range(2):
            try:
                return await asyncio.wait_for(context.bot.get_chat_member_count(chat_id),16)
            except (TelegramError, asyncio.TimeoutError) as exc:
                LOG.warning('WELCOME96 stage=member_count group=%s attempt=%s reason=%s',chat_id,attempt+1,type(exc).__name__)
                if attempt == 0: await asyncio.sleep(0.8)
        raise RuntimeError('Member count unavailable; ordinal not invented')

    async def delete_old(self, context, chat_id, current_id):
        for message_id in await self.store('sent',chat_id):
            if message_id == current_id: continue
            try:
                await context.bot.delete_message(chat_id,message_id,read_timeout=15,connect_timeout=10,pool_timeout=15)
            except BadRequest as exc:
                # A Telegram "not found" response is evidence of absence. Permission
                # or age errors are not; keep those IDs for later retry.
                if 'message to delete not found' in str(exc).lower():
                    await self.store('deleted',chat_id,message_id)
                else:
                    LOG.warning('WELCOME96 stage=delete group=%s reason=BadRequest',chat_id)
            except (TelegramError, OSError) as exc:
                LOG.warning('WELCOME96 stage=delete group=%s reason=%s',chat_id,type(exc).__name__)
            else:
                await self.store('deleted',chat_id,message_id)

    def schedule(self, context, chat, user, key, source, *, thread=None, test=False, ordinal_offset=0):
        """Assign a publish ticket immediately, before asynchronous work starts.

        This fixes a starvation/order bug when events arrive in one Telegram
        update and the downstream HTTP requests finish out of order.
        """
        if not self.enabled:
            LOG.warning('WELCOME96 skipped disabled=1 group=%s', chat.id)
            return
        if chat.id not in self.allowed:
            LOG.warning('WELCOME96 skipped unauthorized_group=%s source=%s', chat.id, source)
            return
        if self.waiting[chat.id] >= self.max_waiting:
            LOG.warning('WELCOME96 stage=queue dropped=1 group=%s', chat.id)
            return
        self.sequence[chat.id] += 1
        ticket = self.sequence[chat.id]
        self.waiting[chat.id] += 1
        try:
            context.application.create_task(
                self.process(context, chat, user, key, source, thread, test,
                             ordinal_offset, ticket), name='welcome96')
        except BaseException:
            # create_task normally cannot fail in an active app. Do not leave
            # an unawaitable turn outstanding; a failing scheduler is fatal.
            self.waiting[chat.id] = max(0, self.waiting[chat.id] - 1)
            raise

    async def wait_publish_turn(self, chat_id, ticket):
        async with self.turn_conditions[chat_id]:
            await self.turn_conditions[chat_id].wait_for(
                lambda: self.next_to_publish[chat_id] == ticket)

    async def finish_publish_turn(self, chat_id, ticket):
        """Allow other tickets to advance even when a preparation has failed.

        A prepared future ticket may finish before an earlier one; retain it
        as completed until every earlier ticket has advanced. Never leak a lock.
        """
        async with self.turn_conditions[chat_id]:
            completed = self.finished[chat_id]
            completed.add(ticket)
            while self.next_to_publish[chat_id] in completed:
                completed.remove(self.next_to_publish[chat_id])
                self.next_to_publish[chat_id] += 1
            self.turn_conditions[chat_id].notify_all()

    async def process(self, context, chat, user, key, source, thread, test,
                      ordinal_offset=0, ticket=None):
        begun = time.monotonic()
        if ticket is None:
            # Direct invocations in external tests, not from the normal router.
            self.sequence[chat.id] += 1
            ticket = self.sequence[chat.id]
        stage = ['claim']
        inputs_ms = api_ms = cdn_ms = send_ms = queue_ms = pipeline_wait_ms = prerender_wait_ms = 0
        slot_acquired = False
        try:
            # IMPORTANT: acquire bounded capacity *before* the threaded SQLite
            # claim. SQLite completes out of ticket order, and the previous
            # claim-before-capacity code could let later tickets occupy all
            # slots while an earlier ticket waited. Since publishing remains
            # strictly ordered, that produced a genuine deadlock under bursts.
            # asyncio.Semaphore queues here in application task creation order.
            stage[0] = 'pipeline_capacity'
            start = time.monotonic()
            await self.pipeline_slots.acquire()
            slot_acquired = True
            pipeline_wait_ms = round((time.monotonic() - start) * 1000)
            stage[0] = 'claim'
            if not test:
                claim, reason = await self.store('claim', key, chat.id, user.id,
                                                 int(time.time()), self.dedup_seconds)
                if not claim:
                    LOG.info('WELCOME96 duplicate group=%s cause=%s', chat.id, reason)
                    return
            else:
                await self.store('claim', key, chat.id, user.id, 0, 0)

            # Phase A: prepare + render + download concurrently, bounded by
            # independent global semaphores. No group lock is held here.
            stage[0] = 'member_count_or_avatar'
            start = time.monotonic()
            number, avatar = await asyncio.gather(
                self.member_number(context, chat.id), self.avatar(user))
            count = max(1, number + ordinal_offset)
            inputs_ms = round((time.monotonic() - start) * 1000)
            fingerprint = video_fingerprint(chat, user, count, avatar)
            cache_id = await self.store('cache_get', chat.id, user.id, fingerprint,
                                        int(time.time()), self.file_cache_ttl)
            binary = None
            url = None
            if not cache_id:
                LOG.info('WELCOME96 file_id_cache_hit=0 group=%s', chat.id)
                stage[0] = 'prerender_lookup'
                if (chat.id,user.id) in self.prerender_jobs:
                    prerender_started = time.monotonic()
                    binary = await self._reuse_prerender(chat,user,fingerprint)
                    prerender_wait_ms = round((time.monotonic() - prerender_started)*1000)
                if binary is None:
                    stage[0] = 'api_post'
                    start = time.monotonic()
                    async with self.api_slots:
                        url = await self.api_video_url(user, count, chat, avatar)
                    api_ms = round((time.monotonic() - start) * 1000)
                    if self.send_mode == 'upload':
                        stage[0] = 'cdn_download'
                        start = time.monotonic()
                        async with self.cdn_slots:
                            binary = await self.fetch_video(url)
                        cdn_ms = round((time.monotonic() - start) * 1000)

            # Phase B: strictly ordered Telegram send, state commit and delete.
            # Preparation of other users can continue during this entire phase.
            stage[0] = 'publish_queue'
            start = time.monotonic()
            await self.wait_publish_turn(chat.id, ticket)
            queue_ms = round((time.monotonic() - start) * 1000)
            posted = None
            method = 'upload'
            if cache_id:
                stage[0] = 'telegram_send'
                start = time.monotonic()
                try:
                    posted = await _behanc_strip_welcome_video_caption(context.bot.send_video)(
                        chat_id=chat.id, video=cache_id, caption=caption_of(user),
                        supports_streaming=True, connect_timeout=12, pool_timeout=20,
                        read_timeout=45, write_timeout=45,
                        message_thread_id=thread)
                except BadRequest as exc:
                    if not stale_file_id_error(exc):
                        raise
                    LOG.info('WELCOME96 stale_file_id cache_evict=1 group=%s', chat.id)
                    await self.store('cache_evict', chat.id, user.id, fingerprint)
                    cache_id = None
                else:
                    method = 'file_id'
                    send_ms = round((time.monotonic() - start) * 1000)
                    LOG.info('WELCOME96 file_id_cache_hit=1 group=%s send_ms=%s',
                             chat.id, send_ms)
            if posted is None:
                if url is None and binary is None:
                    # Rare stale file_id: a definite Telegram rejection permits
                    # one regeneration. This may block a turn but stays safe.
                    stage[0] = 'api_post'
                    start = time.monotonic()
                    async with self.api_slots:
                        url = await self.api_video_url(user, count, chat, avatar)
                    api_ms += round((time.monotonic() - start) * 1000)
                if binary is None and self.send_mode == 'upload':
                    stage[0] = 'cdn_download'
                    start = time.monotonic()
                    async with self.cdn_slots:
                        binary = await self.fetch_video(url)
                    cdn_ms += round((time.monotonic() - start) * 1000)
                stage[0] = 'telegram_send'
                start = time.monotonic()
                if binary is None:
                    # Explicit opt-in auto mode; may download after definite URL
                    # rejection. Never retry after an ambiguous Telegram timeout.
                    posted, method, fallback_cdn_ms = await self.deliver_video(
                        context, chat, user, thread, url, stage)
                    cdn_ms += fallback_cdn_ms
                    send_ms = round((time.monotonic() - start) * 1000) - fallback_cdn_ms
                else:
                    stream = io.BytesIO(binary)
                    stream.name = 'welcome.mp4'
                    posted = await _behanc_strip_welcome_video_caption(context.bot.send_video)(
                        chat_id=chat.id, video=stream,
                        caption=caption_of(user), supports_streaming=True,
                        connect_timeout=12, pool_timeout=20, read_timeout=50,
                        write_timeout=100, message_thread_id=thread)
                    method = 'upload'
                    send_ms = round((time.monotonic() - start) * 1000)
                    LOG.info('WELCOME96 send_mode=upload group=%s bytes=%s', chat.id, len(binary))
            stage[0] = 'state_commit'
            await self.store('record_sent', key, chat.id, posted.message_id)
            if method != 'file_id' and self.file_cache_ttl:
                video = getattr(posted, 'video', None)
                file_id = getattr(video, 'file_id', None)
                try:
                    await self.store('cache_put', chat.id, user.id, fingerprint,
                                     file_id, int(time.time()))
                except (sqlite3.Error, ValueError, OSError) as exc:
                    LOG.warning('WELCOME96 cache_write reason=%s', type(exc).__name__)
            stage[0] = 'delete_previous'
            delete_begin = time.monotonic()
            await self.delete_old(context, chat.id, posted.message_id)
            delete_ms = round((time.monotonic() - delete_begin)*1000)
            elapsed_ms = round((time.monotonic() - begun) * 1000)
            LOG.info('WELCOME96 delivered group=%s source=%s member_count=%s video_id=%s ticket=%s',
                     chat.id, source, count, posted.message_id, ticket)
            LOG.info('WELCOME96 perf group=%s method=%s inputs_ms=%s api_ms=%s '
                     'cdn_ms=%s send_ms=%s delete_ms=%s queue_ms=%s pipeline_wait_ms=%s prerender_wait_ms=%s total_ms=%s pool_open=%s pool_reuse=%s',
                     chat.id, method, inputs_ms, api_ms, cdn_ms, send_ms, delete_ms,
                     queue_ms, pipeline_wait_ms, prerender_wait_ms, elapsed_ms,
                     self.http_pool.opened, self.http_pool.reused)
        except (httpx.HTTPError, TelegramError, asyncio.TimeoutError, ValueError,
                OSError, RuntimeError, sqlite3.Error) as exc:
            ambiguous = stage[0] == 'telegram_send' and isinstance(exc, NetworkError)
            status = exc.status if isinstance(exc, (APIRejected, APIFormatError, CDNDownloadError)) else None
            code = exc.code if isinstance(exc, (APIRejected, APIFormatError, CDNDownloadError)) else ''
            LOG.warning('WELCOME96 failed group=%s stage=%s reason=%s http_status=%s '
                        'api_code=%s uncertain=%s elapsed_ms=%s ticket=%s',
                        chat.id, stage[0], type(exc).__name__, status or '-',
                        code or '-', ambiguous, round((time.monotonic()-begun)*1000), ticket)
            if test:
                try:
                    await context.bot.send_message(chat.id,
                        (f'WELCOME TEST FAILED | stage={stage[0]} | '
                         f'reason={type(exc).__name__}' +
                         (f' | HTTP {status}' if status else '') +
                         (f' | code={code}' if code else '')))
                except TelegramError:
                    pass
            try:
                await self.store('phase', key,
                                 'uncertain' if ambiguous else 'failed',
                                 f'{stage[0]}:{type(exc).__name__}')
            except sqlite3.Error:
                LOG.exception('WELCOME96 state write failed group=%s', chat.id)
        except asyncio.CancelledError:
            # Do not suppress cancellation on shutdown. Tickets still advance
            # in finally, so other tasks cannot be stranded.
            LOG.info('WELCOME96 cancelled group=%s ticket=%s stage=%s',chat.id,ticket,stage[0])
            raise
        finally:
            # Always advance even for failures, duplicates and cancellations.
            await asyncio.shield(self.finish_publish_turn(chat.id, ticket))
            if slot_acquired:
                self.pipeline_slots.release()
            self.waiting[chat.id] = max(0, self.waiting[chat.id] - 1)

    async def _speculative_video(self, user, count, chat, avatar):
        """Render and download a proposed welcome while admission is pending.

        This runs only after explicit MG_WELCOME_PRERENDER_PENDING=1. It never
        posts to Telegram, and the actual member count is checked on admission.
        """
        async with self.prerender_slots:
            async with self.api_slots:
                url = await self.api_video_url(user, count, chat, avatar)
            async with self.cdn_slots:
                data = await self.fetch_video(url)
            if len(data) > 5_000_000:
                raise APIFormatError('cdn_video_too_large')
            return data

    def _prerender_job_alive(self, job, now):
        """Retain confirmed MP4 bytes overnight; never retain stalled jobs."""
        age = now - job['created']
        if age <= self.prerender_ttl:
            return True
        return (age <= self.prerender_ready_ttl and any(
            candidate_ready(item['task']) for item in job['variants'].values()))

    async def _schedule_prerender(self, chat, user, avatar, context):
        """Generate bounded adjacent member-number candidates before approval.

        The join number can decrease between request and admission (the live
        logs observed proposed 286, actual 285). Exactly two numbers are
        considered: current member count, and current count + 1. We do not
        guess a number from old join events or substitute the wrong video.
        """
        if not self.prerender_enabled or self.send_mode != 'upload':
            return
        now = time.monotonic()
        for key, job in list(self.prerender_jobs.items()):
            if not self._prerender_job_alive(job, now):
                for item in job['variants'].values():
                    if not item['task'].done(): item['task'].cancel()
                self.prerender_jobs.pop(key, None)
        key = (chat.id, user.id)
        if key in self.prerender_jobs:
            return
        if chat.id in self.prerender_reserved:
            LOG.info('WELCOME96 prerender_skipped group=%s reason=group_busy', chat.id)
            return
        existing = sum(1 for group, _ in self.prerender_jobs if group == chat.id)
        if existing >= self.prerender_per_group_limit:
            LOG.info('WELCOME96 prerender_skipped group=%s reason=group_capacity', chat.id)
            return
        if len(self.prerender_jobs) + len(self.prerender_reserved) >= self.prerender_group_limit:
            LOG.info('WELCOME96 prerender_skipped group=%s reason=global_capacity', chat.id)
            return
        # Reserve synchronously before the first await to prevent races.
        self.prerender_reserved.add(chat.id)
        tasks = {}
        try:
            baseline = await self.member_number(context, chat.id)
            # Baseline may be 0 in a very small group; only valid ordinals.
            candidates = [baseline + 1]
            if self.prerender_neighbors == 2 and baseline >= 1:
                candidates.append(baseline)
            # Deduplicate candidates before allocating external API work.
            for count in dict.fromkeys(candidates):
                fingerprint = video_fingerprint(chat, user, count, avatar)
                cached = await self.store('cache_get', chat.id, user.id, fingerprint,
                                          int(time.time()), self.file_cache_ttl)
                if cached:
                    LOG.info('WELCOME96 prerender_candidate_cached group=%s member_count=%s',chat.id,count)
                    continue
                task = context.application.create_task(
                    self._speculative_video(user, count, chat, avatar),
                    name='welcome96_prerender')
                tasks[fingerprint] = {'task':task, 'count':count}
                # Every background task must consume its result even if a
                # request is never approved. No silent asyncio exceptions.
                # Capture the *completed* result, not just a future exception.
                # No PII, signed CDN URL or provider response body in the log.
                def consume(done, group_id=chat.id, number=count):
                    if done.cancelled():
                        return
                    try:
                        exc = done.exception()
                    except (RuntimeError, asyncio.CancelledError):
                        return
                    if exc is None:
                        LOG.info('WELCOME96 prerender_candidate_ready group=%s member_count=%s',
                                 group_id, number)
                    else:
                        status = getattr(exc, 'status', 0)
                        code = getattr(exc, 'code', '')
                        LOG.warning('WELCOME96 prerender_candidate_failed group=%s member_count=%s '
                                    'reason=%s http_status=%s code=%s',
                                    group_id, number, type(exc).__name__, status or '-', code or '-')
                task.add_done_callback(consume)
            if tasks:
                self.prerender_jobs[key] = {
                    'variants':tasks, 'created':time.monotonic()}
            else:
                LOG.info('WELCOME96 prerender_skipped group=%s reason=all_cached',chat.id)
        except (TelegramError, asyncio.TimeoutError, ValueError,
                RuntimeError, OSError, sqlite3.Error) as exc:
            for item in tasks.values():
                item['task'].cancel()
            LOG.warning('WELCOME96 prerender_skipped group=%s reason=%s',chat.id,type(exc).__name__)
            return
        finally:
            self.prerender_reserved.discard(chat.id)
        LOG.info('WELCOME96 prerender_started group=%s proposed_counts=%s candidates=%s',
                 chat.id, ','.join(str(x['count']) for x in tasks.values()),len(tasks))

    async def _reuse_prerender(self, chat, user, fingerprint):
        job = self.prerender_jobs.pop((chat.id, user.id), None)
        if job is None:
            return None
        items = job['variants']
        selected = items.get(fingerprint)
        # Cancel unused variants promptly; never send an inaccurate ordinal.
        for fp,item in items.items():
            if fp != fingerprint and not item['task'].done():
                item['task'].cancel()
        # An already prepared video remains valid longer than an unfinished
        # request, but only if this *exact* fingerprint matches and succeeded.
        now = time.monotonic()
        if selected is None or not self._prerender_job_alive(job, now):
            if selected and not selected['task'].done():
                selected['task'].cancel()
            LOG.info('WELCOME96 prerender_discarded group=%s reason=%s options=%s',
                     chat.id, 'expired' if selected else 'ordinal_outside_window',len(items))
            return None
        task = selected['task']
        try:
            data = await asyncio.wait_for(asyncio.shield(task),self.prerender_wait)
        except (httpx.HTTPError, TelegramError, asyncio.TimeoutError,
                ValueError, RuntimeError, OSError, asyncio.CancelledError) as exc:
            if not task.done():task.cancel()
            LOG.warning('WELCOME96 prerender_unavailable group=%s reason=%s',chat.id,type(exc).__name__)
            return None
        LOG.info('WELCOME96 prerender_reused=1 group=%s member_count=%s bytes=%s',
                 chat.id,selected['count'],len(data))
        return data

    async def join_request(self, update, context):
        """Diagnose real Telegram chat_join_request events before gating pre-generation.

        Never log member identity, photos, invite links or credentials.
        This method does not approve/reject the request.
        """
        request = getattr(update, 'chat_join_request', None)
        if request is None:
            return
        chat = getattr(request, 'chat', None)
        user = getattr(request, 'from_user', None)
        self.join_requests_seen += 1
        group_id = getattr(chat, 'id', None)
        LOG.info('WELCOME96 join_request_received group=%s count_seen=%s',
                 group_id, self.join_requests_seen)
        reason = None
        if chat is None or user is None:
            reason = 'missing_chat_or_user'
        elif not self.enabled:
            reason = 'module_disabled'
        elif not self.prerender_enabled:
            reason = 'prerender_disabled'
        elif bool(getattr(user, 'is_bot', False)):
            reason = 'requester_is_bot'
        elif not await self.authorized(chat.id):
            reason = 'group_not_authorized'
        if reason:
            self.join_requests_blocked[reason] += 1
            LOG.info('WELCOME96 join_request_skipped group=%s reason=%s',
                     group_id, reason)
            return
        self.join_requests_eligible += 1
        LOG.info('WELCOME96 join_request_accepted group=%s eligible=%s',
                 chat.id, self.join_requests_eligible)
        async def prewarm():
            async with self.prefetch_slots:
                try:
                    LOG.info('WELCOME96 avatar_prefetch_started group=%s', chat.id)
                    avatar = await self.avatar(user)
                    LOG.info('WELCOME96 avatar_prefetch_ready group=%s', chat.id)
                    await self._schedule_prerender(chat, user, avatar, context)
                except (TelegramError, asyncio.TimeoutError, ValueError,
                        RuntimeError, OSError) as exc:
                    LOG.warning('WELCOME96 avatar_prefetch_error group=%s reason=%s',
                                chat.id, type(exc).__name__)
        context.application.create_task(prewarm(), name='welcome96_prefetch')

    async def new_members_message(self, update, context):
        msg=update.message
        chat=update.effective_chat
        if not msg or not chat: return
        members=[x for x in (msg.new_chat_members or ()) if not x.is_bot]
        if not members or not await self.authorized(chat.id): return
        LOG.info('WELCOME96 join_received source=service group=%s count=%s',chat.id,len(members))
        for index,user in enumerate(members):
            key=f'm:{chat.id}:{msg.message_id}:{user.id}'
            self.schedule(context,chat,user,key,'service',thread=getattr(msg,'message_thread_id',None),
                          ordinal_offset=index-(len(members)-1))

    async def left_member_message(self, update, context):
        msg=update.message
        if msg and msg.left_chat_member and update.effective_chat:
            try:
                await self.store('leave',update.effective_chat.id,msg.left_chat_member.id)
            except sqlite3.Error:
                LOG.warning('WELCOME96 stage=left_message_db error=1')

    async def member_change(self, update, context):
        change=update.chat_member
        if not change: return
        chat=change.chat
        member=change.new_chat_member.user
        if active(change.old_chat_member) and not active(change.new_chat_member):
            try:
                await self.store('leave',chat.id,member.id)
            except sqlite3.Error as exc:
                LOG.warning('WELCOME96 stage=leave_db group=%s reason=%s',chat.id,type(exc).__name__)
            return
        if not joined(change) or member.is_bot: return
        if not await self.authorized(chat.id): return
        LOG.info('WELCOME96 join_received source=chat_member group=%s count=1',chat.id)
        key=f'cm:{chat.id}:{update.update_id}:{member.id}'
        self.schedule(context,chat,member,key,'chat_member')

    async def command_check(self, update, context):
        chat=update.effective_chat
        user=update.effective_user
        if not chat or chat.type not in ('group','supergroup'): return
        if not await self.verify_admin(context,chat,user): return
        await self.authorized(chat.id)
        if chat.id not in self.allowed:
            await context.bot.send_message(chat.id,
                'WELCOME96 | Grupo não autorizado. Proprietário: /p -100... na DM do bot.')
            return
        try:
            me=await context.bot.get_chat_member(chat.id,context.bot.id)
            count=await context.bot.get_chat_member_count(chat.id)
            deletes=getattr(me,'can_delete_messages',False)
            can_invite = bool(getattr(me, 'can_invite_users', False))
            eligibility = ('OK' if can_invite else 'AUSENTE: habilite Convidar usuários/aprovar entradas nas permissões do bot')
            permission=(me.status in ('administrator','creator','owner'))
            text=(f'BEHANC WELCOME v6.27.96\n'
                  f'Ativo: {self.enabled}\nGrupo autorizado: sim\n'
                  f'Eventos: message + chat_member + chat_join_request\n'
                  f'Pré-geração durante aprovação: {self.prerender_enabled}\n'
                  f'Vídeos preparados: até {self.prerender_ready_ttl // 3600}h em memória\n'
                  f'Administrador: {permission}\nExcluir mensagens: {bool(deletes)}\n'
                  f'Aprovar solicitações (can_invite_users): {can_invite}\n'
                  f'Pré-geração possível: {self.enabled and self.prerender_enabled and can_invite}\n'
                  f'Solicitações recebidas desde início: {self.join_requests_seen}\n'
                  f'Solicitações aptas à pré-geração: {self.join_requests_eligible}\n'
                  f'Diagnóstico de solicitações: {eligibility}\n'
                  f'Membros atuais: {count}\nFila atual: {self.waiting[chat.id]}\n'
                  'Teste de vídeo: /welcometest')
        except TelegramError as exc:
            text=f'BEHANC WELCOME | Erro diagnóstico: {type(exc).__name__}'
        await context.bot.send_message(chat.id,text)

    async def verify_admin(self,context,chat,user):
        try:
            role=await context.bot.get_chat_member(chat.id,user.id)
            return role.status in ('administrator','creator','owner')
        except TelegramError:
            return False

    async def command_test(self,update,context):
        chat=update.effective_chat
        user=update.effective_user
        if not chat or chat.type not in ('group','supergroup'): return
        if not await self.verify_admin(context,chat,user): return
        await self.authorized(chat.id)
        if chat.id not in self.allowed:
            await context.bot.send_message(chat.id,
                'WELCOME96 | Grupo não autorizado. Use /p -100... na DM do bot.')
            return
        # Reply to a member's message to reproduce their real avatar/name input.
        # Keep admin-only permissions; never expose profile data in diagnostics.
        msg = update.message
        target = getattr(getattr(msg, 'reply_to_message', None), 'from_user', None)
        if target is not None and not target.is_bot:
            user = target
        key=f'test:{chat.id}:{update.update_id}:{user.id}'
        LOG.info('WELCOME96 manual_test group=%s target=reply_member',chat.id) if target is not None else LOG.info('WELCOME96 manual_test group=%s target=admin',chat.id)
        self.schedule(context,chat,user,key,'manual_test',thread=getattr(msg,'message_thread_id',None),test=True)


def install(app,service):
    if getattr(service,'welcome96',None) is not None:
        raise RuntimeError('WELCOME96 registered twice')
    allowlist=allowed_groups(service)
    handler=Welcome96(service,allowlist)
    handler.db.parent.mkdir(parents=True,exist_ok=True)
    db_op(str(handler.db),'init')
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.StatusUpdate.NEW_CHAT_MEMBERS,
                                   handler.new_members_message),group=-20)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.StatusUpdate.LEFT_CHAT_MEMBER,
                                   handler.left_member_message),group=-20)
    app.add_handler(ChatMemberHandler(handler.member_change,ChatMemberHandler.CHAT_MEMBER),group=-20)
    app.add_handler(ChatJoinRequestHandler(handler.join_request),group=-20)
    app.add_handler(CommandHandler('welcomecheck',handler.command_check),group=-20)
    app.add_handler(CommandHandler('welcometest',handler.command_test),group=-20)
    service.welcome96=handler
    # CommandHandler.commands is the stable PTB v22.8 API.
    existing = [(group, item) for group, entries in app.handlers.items()
                for item in entries if isinstance(item, CommandHandler)
                and 'p' in getattr(item,'commands',())]
    if existing:
        app.add_handler(CommandHandler('p',handler.observe_p,
                        filters=filters.ChatType.PRIVATE),
                        group=max(0,max(group for group,_ in existing))+1)
        LOG.info('WELCOME96 p_bridge=observer existing_command=1')
    else:
        app.add_handler(CommandHandler('p',handler.command_p,
                        filters=filters.ChatType.PRIVATE),group=4)
        LOG.info('WELCOME96 p_bridge=native existing_command=0')
    LOG.info('WELCOME96 installed enabled=%s groups=%s handlers=service,chat_member,chat_join_request',handler.enabled,','.join(map(str,sorted(allowlist))))
    return handler
