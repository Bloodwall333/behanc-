"""BEHANC /ney: upload validated images from the public Zone API.

No separate transport/session, polling, scheduler or resident worker.
No caption. Replies are best effort and never required for delivery.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from io import BytesIO
import logging
import re
import time
from urllib.parse import urlsplit, urljoin

import httpx
from telegram import ReplyParameters
from telegram.error import BadRequest
from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler, filters

LOG = logging.getLogger('behanc.ney')
ENDPOINT = 'https://zone.api.br/v1/placas/neymar-placa'
CDN_HOSTS = frozenset({'cdn.zone.api.br'})
MAX_TEXT = 180
MAX_IMAGE = 9 * 1024 * 1024
MAX_PENDING = 6
COOLDOWN = 4
TRACK_TTL = 1800
REQUEST_PATTERN = re.compile(r'^\s*/ney(?:@[A-Za-z0-9_]{5,32})?(?:\s+([\s\S]*))?$', re.I)


class NeyError(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def parse_text(value: str) -> str:
    match = REQUEST_PATTERN.fullmatch(value or '')
    if match is None:
        raise NeyError('invalid_command')
    payload = re.sub(r'\s+', ' ', (match.group(1) or '').strip())
    if not payload:
        raise NeyError('text_required')
    if len(payload) > MAX_TEXT or any(ord(ch) < 32 for ch in payload):
        raise NeyError('text_invalid')
    return payload


def image_url(json_payload) -> str:
    if not isinstance(json_payload, dict) or json_payload.get('status') is not True:
        raise NeyError('provider_failed')
    url = json_payload.get('imagem')
    if not isinstance(url, str) or len(url) > 1500:
        raise NeyError('missing_image')
    try:
        parts = urlsplit(url)
        valid = (parts.scheme == 'https' and parts.hostname in CDN_HOSTS and
                 parts.port in (None, 443) and not parts.username and
                 not parts.password and bool(parts.path) and not parts.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise NeyError('untrusted_image_host')
    return url


async def zone_request(text: str, client: httpx.AsyncClient) -> str:
    try:
        response = await client.get(ENDPOINT, params={'texto': text})
    except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError) as exc:
        raise NeyError('provider_network') from exc
    if response.status_code == 429:
        raise NeyError('provider_rate_limited')
    if response.status_code in (500, 502, 503, 504):
        raise NeyError('provider_unavailable')
    if response.status_code != 200:
        raise NeyError('provider_http_' + str(response.status_code))
    if len(response.content) > 32_000:
        raise NeyError('provider_response_too_large')
    try:
        return image_url(response.json())
    except (ValueError, UnicodeError) as exc:
        raise NeyError('provider_json_invalid') from exc


async def get_image(url: str, client: httpx.AsyncClient) -> bytes:
    # CDN may redirect; accept only two same-trust-domain HTTPS redirects.
    for redirect_index in range(3):
        image_url({'status': True, 'imagem': url})
        try:
            async with client.stream('GET', url) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    if redirect_index >= 2:
                        raise NeyError('cdn_redirect_limit')
                    location = response.headers.get('location', '')
                    if not location:
                        raise NeyError('cdn_redirect_missing')
                    redirected = urljoin(url, location)
                    image_url({'status': True, 'imagem': redirected})
                    url = redirected
                    continue
                if response.status_code != 200:
                    raise NeyError('cdn_http_' + str(response.status_code))
                expected_size = response.headers.get('content-length')
                if expected_size:
                    try:
                        if int(expected_size) > MAX_IMAGE:
                            raise NeyError('invalid_image_size')
                    except ValueError:
                        pass
                pieces, total = [], 0
                async for part in response.aiter_bytes(chunk_size=65536):
                    total += len(part)
                    if total > MAX_IMAGE:
                        raise NeyError('invalid_image_size')
                    pieces.append(part)
                data = b''.join(pieces)
                if len(data) < 64:
                    raise NeyError('cdn_image_too_small')
                return data
        except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError) as exc:
            raise NeyError('cdn_network') from exc
    raise NeyError('cdn_redirect_limit')


def photo_upload(data: bytes) -> BytesIO:
    """Normalize png/webp/jpeg etc to one predictable, size-safe JPEG."""
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
        from PIL import Image as PILImage
    except ImportError as exc:
        raise NeyError('pillow_missing') from exc
    try:
        with PILImage.open(BytesIO(data)) as src:
            if src.width <= 0 or src.height <= 0 or src.width * src.height > 24_000_000:
                raise NeyError('image_dimensions')
            if src.width / src.height > 20 or src.height / src.width > 20:
                raise NeyError('image_aspect_ratio')
            src.seek(0)
            src.load()
            im = ImageOps.exif_transpose(src)
            if im.mode in ('RGBA', 'LA') or ('transparency' in im.info):
                rgba = im.convert('RGBA')
                background = Image.new('RGB', rgba.size, 'white')
                background.paste(rgba, mask=rgba.getchannel('A'))
                im = background
            else:
                im = im.convert('RGB')
            if max(im.size) > 3600:
                im.thumbnail((3600, 3600), Image.Resampling.LANCZOS)
            if im.width + im.height > 10000:
                raise NeyError('image_dimensions')
            out = BytesIO()
            im.save(out, format='JPEG', quality=89, optimize=True, progressive=False)
            if not 200 < out.tell() < MAX_IMAGE:
                raise NeyError('encoded_image_size')
            out.seek(0)
            out.name = 'BEHANC_ney.jpg'
            return out
    except NeyError:
        raise
    except (OSError, ValueError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise NeyError('image_decode_failed') from exc


async def allowed(service, update):
    chat = getattr(update, 'effective_chat', None)
    if chat is None or chat.type not in ('private', 'group', 'supergroup'):
        return False
    if chat.type == 'private':
        return True
    mg = getattr(service, 'multigroup', None)
    check = getattr(mg, 'is_allowed', None)
    if callable(check):
        result = check(chat.id)
        if asyncio.iscoroutine(result):
            result = await result
        return bool(result)
    primary = getattr(getattr(getattr(service, 'voice', None), 'cfg', None), 'chat_id', None)
    return primary is not None and chat.id == primary


def bad_request_kind(exc) -> str:
    """Keep diagnostic reason without logging personal text, URLs or tokens."""
    description = str(exc).lower()
    for token, category in (
        ('message to be replied not found', 'reply_missing'),
        ('reply message not found', 'reply_missing'),
        ('message to reply not found', 'reply_missing'),
        ('message_id_invalid', 'reply_missing'),
        ('reply_to_message_id_invalid', 'reply_missing'),
        ('message thread not found', 'thread_missing'),
        ('photo_invalid_dimensions', 'photo_invalid_dimensions'),
        ('photo invalid dimensions', 'photo_invalid_dimensions'),
        ('image_process_failed', 'image_process_failed'),
        ('wrong file identifier', 'invalid_photo_payload'),
        ('failed to get http url content', 'cdn_fetch_rejected'),
        ('chat_write_forbidden', 'write_forbidden'),
        ('not enough rights', 'write_forbidden'),
        ('not found', 'not_found'),
    ):
        if token in description:
            return category
    return 'telegram_bad_request_other'


def safe_bad_request_detail(exc) -> str:
    raw = str(exc).lower()[:180]
    if ('http' in raw or 'token' in raw or '@' in raw or '/' in raw):
        return 'redacted'
    raw = re.sub(r'\d+', '#', raw)
    return re.sub(r'[^a-z_ #:-]', '', raw).strip()[:110] or 'unspecified'


class Runtime:
    def __init__(self, app, service):
        self.app = app
        self.service = service
        self.slots = asyncio.Semaphore(2)
        self.tasks: set[asyncio.Task] = set()
        self.seen: OrderedDict[tuple[int, int], float] = OrderedDict()
        self.last_user: dict[tuple[int, int], float] = {}
        # Only message metadata, no content, DB, or persistent state.
        self.recent: OrderedDict[tuple[int, int, int | None], tuple[int, float]] = OrderedDict()

    async def observe(self, update, context):
        msg = getattr(update, 'effective_message', None)
        user = getattr(update, 'effective_user', None)
        if not msg or not user or getattr(user, 'is_bot', False):
            return
        if not getattr(msg, 'message_id', None) or getattr(msg, 'chat_id', None) is None:
            return
        sender = getattr(msg, 'from_user', None)
        if sender is None or getattr(sender, 'id', None) != user.id:
            return
        if (getattr(msg, 'text', '') or '').lstrip().startswith('/'):
            return
        now = time.monotonic()
        key = (msg.chat_id, user.id, getattr(msg, 'message_thread_id', None))
        current = self.recent.get(key)
        if current and current[0] >= msg.message_id:
            return
        self.recent[key] = (msg.message_id, now)
        self.recent.move_to_end(key)
        while self.recent and (len(self.recent) > 512 or now - next(iter(self.recent.values()))[1] > TRACK_TTL):
            self.recent.popitem(last=False)

    async def handle(self, update, context):
        try:
            await self.admit(update, context)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('ney admission_failed kind=%s', type(exc).__name__)
        raise ApplicationHandlerStop

    async def admit(self, update, context):
        msg = getattr(update, 'effective_message', None)
        user = getattr(update, 'effective_user', None)
        if msg is None or user is None or getattr(user, 'is_bot', False):
            return
        if not await allowed(self.service, update):
            return
        try:
            text = parse_text(getattr(msg, 'text', '') or '')
        except NeyError as exc:
            if exc.reason == 'text_required':
                try:
                    await msg.reply_text('Use /ney followed by your text.', do_quote=False)
                except Exception:
                    LOG.warning('ney usage_delivery_failed')
            return
        now = time.monotonic()
        key = (msg.chat_id, msg.message_id)
        while self.seen and (len(self.seen) > 2048 or now - next(iter(self.seen.values())) > 600):
            self.seen.popitem(last=False)
        if key in self.seen:
            return
        self.seen[key] = now
        actor = (msg.chat_id, user.id)
        if now - self.last_user.get(actor, -999) < COOLDOWN:
            return
        self.last_user[actor] = now
        if len(self.tasks) >= MAX_PENDING:
            return
        thread_id = getattr(msg, 'message_thread_id', None)
        reply_obj = getattr(msg, 'reply_to_message', None)
        reply_id = getattr(reply_obj, 'message_id', None)
        if reply_id is None:
            record = self.recent.get((msg.chat_id, user.id, thread_id))
            if record and now - record[1] <= TRACK_TTL:
                reply_id = record[0]
        task = asyncio.create_task(self._generate(msg.chat_id, thread_id, text, reply_id), name='behanc_ney')
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _send(self, photo: BytesIO, chat_id, thread_id, reply_id):
        opts = {'chat_id': chat_id, 'photo': photo,
                'connect_timeout': 12, 'read_timeout': 30, 'write_timeout': 45, 'pool_timeout': 10}
        if thread_id is not None:
            opts['message_thread_id'] = thread_id
        if reply_id is not None:
            opts['reply_parameters'] = ReplyParameters(message_id=reply_id, allow_sending_without_reply=True)
        try:
            return await self.app.bot.send_photo(**opts)
        except BadRequest as exc:
            kind = bad_request_kind(exc)
            if kind == 'reply_missing' and reply_id is not None:
                # Telegram explicitly refused the reply, so no message was sent.
                LOG.info('ney reply_unavailable action=send_standalone chat=%s', chat_id)
                if hasattr(photo, 'seek'):
                    photo.seek(0)
                opts.pop('reply_parameters', None)
                return await self.app.bot.send_photo(**opts)
            if kind == 'thread_missing' and thread_id is not None:
                # The topic disappeared; retry once in the group without a reply.
                LOG.info('ney thread_unavailable action=send_main_chat chat=%s', chat_id)
                if hasattr(photo, 'seek'):
                    photo.seek(0)
                opts.pop('reply_parameters', None)
                opts.pop('message_thread_id', None)
                return await self.app.bot.send_photo(**opts)
            raise

    async def _generate(self, chat_id: int, thread_id, text: str, reply_id=None):
        try:
            async with self.slots:
                async with httpx.AsyncClient(
                    trust_env=False, follow_redirects=False,
                    timeout=httpx.Timeout(connect=8, read=20, write=12, pool=5),
                    limits=httpx.Limits(max_connections=3, max_keepalive_connections=2),
                    headers={'Accept': 'image/webp,image/png,image/jpeg,image/*;q=0.9,*/*;q=0.2'},
                ) as client:
                    url = await zone_request(text, client)
                    try:
                        payload = await get_image(url, client)
                    except NeyError as cdn_error:
                        # No Telegram send has happened yet. In limited CDN
                        # transport failures, ask Telegram to fetch the URL once.
                        if cdn_error.reason not in (
                            'cdn_network', 'cdn_http_403', 'cdn_http_429',
                            'cdn_http_500', 'cdn_http_502', 'cdn_http_503', 'cdn_http_504',
                        ):
                            raise
                        LOG.info('ney cdn_local_unavailable reason=%s action=telegram_url',
                                 cdn_error.reason)
                        await self._send(url, chat_id, thread_id, reply_id)
                        LOG.info('ney delivered method=url_last_resort chat=%s', chat_id)
                        return
                photo = photo_upload(payload)
                try:
                    await self._send(photo, chat_id, thread_id, reply_id)
                    LOG.info('ney delivered method=local_photo reply=%s chat=%s',
                             bool(reply_id), chat_id)
                except BadRequest as exc:
                    category = bad_request_kind(exc)
                    # Known photo-decoder rejection, not an uncertain network result.
                    # A document is a last-resort valid file, never a second photo.
                    if category in ('photo_invalid_dimensions', 'image_process_failed'):
                        photo.seek(0)
                        opts = {'chat_id': chat_id, 'document': photo,
                                'connect_timeout': 12, 'read_timeout': 30,
                                'write_timeout': 45, 'pool_timeout': 10}
                        if thread_id is not None:
                            opts['message_thread_id'] = thread_id
                        await self.app.bot.send_document(**opts)
                        LOG.info('ney delivered method=local_document chat=%s', chat_id)
                    else:
                        LOG.warning('ney telegram_rejected kind=%s detail=%s chat=%s', category, safe_bad_request_detail(exc), chat_id)
        except asyncio.CancelledError:
            raise
        except NeyError as exc:
            LOG.warning('ney unavailable reason=%s chat=%s', exc.reason, chat_id)
        except BadRequest as exc:
            LOG.warning('ney telegram_rejected kind=%s detail=%s chat=%s', bad_request_kind(exc), safe_bad_request_detail(exc), chat_id)
        except Exception as exc:
            # No resend on a timeout or ambiguous remote outcome.
            LOG.warning('ney failed phase=delivery_or_network kind=%s chat=%s',
                        type(exc).__name__, chat_id)


def install(app, service):
    previous = getattr(service, 'behanc_ney', None)
    if previous is not None:
        return previous
    for handlers in app.handlers.values():
        for handler in handlers:
            if 'ney' in set(getattr(handler, 'commands', ())):
                raise RuntimeError('SAFE STOP | duplicate /ney command handler')
    runtime = Runtime(app, service)
    # First handler for the command, passive metadata observer for other messages.
    group = min(app.handlers, default=0) - 100
    app.add_handler(CommandHandler('ney', runtime.handle), group=group)
    app.add_handler(MessageHandler(filters.ALL, runtime.observe), group=group)
    service.behanc_ney = runtime
    LOG.info('ney registered | local upload; photo only; group=%s', group)
    return runtime
