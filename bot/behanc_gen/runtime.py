"""Non-blocking /gen image editing. No status spam or chat progress counter.

The Telegram reply is the sole image input. The API key stays in local private
settings and never appears in logs or command arguments.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import httpx
from telegram import ReplyParameters
from telegram.error import BadRequest
from telegram.ext import ApplicationHandlerStop, CommandHandler
from ..behanc_maintenance.serial import SerialQueue, QueueFullError, QueueClosedError
from ..behanc_maintenance.delivery import send_with_recovery

LOG = logging.getLogger('behanc.gen')
GROUP = -999_976
MAX_INPUT = 20_000_000  # Bot API download cap; remote service accepts up to 25 MB
MAX_OUTPUT = 22_000_000
MAX_PROMPT = 4000
MAX_JOBS = 12
EDIT_URL = 'https://zone.api.br/api/v2/qwen-edit'
DALLE_URL = 'https://zone.api.br/api/v1/dalle3'
ALLOWED_CDN = frozenset({'cdn.zone.api.br'})
MIME = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp',
        'image/gif': '.gif'}


class GenFailure(Exception):
    def __init__(self, code: str, retry_after=None):
        self.code = re.sub(r'[^a-zA-Z0-9_]', '_', code)[:60]
        self.retry_after = retry_after
        super().__init__(self.code)


def _read_key(data_dir: Path) -> str:
    """Reuse the secured Kordix key if configured (one Zone API key)."""
    env = os.environ.get('BEHANC_ZONE_API_KEY', '').strip()
    if env:
        key = env
    else:
        key = ''
        for path in (data_dir / 'gen' / 'zone.json', data_dir / 'tts' / 'kordix.json'):
            if path.is_symlink():
                raise GenFailure('config_symlink')
            if not path.is_file():
                continue
            if path.stat().st_mode & 0o077:
                raise GenFailure('config_insecure')
            try:
                obj = json.loads(path.read_text(encoding='utf8'))
                key = str(obj.get('apikey', '')).strip()
                if key:
                    break
            except (OSError, ValueError, TypeError):
                raise GenFailure('config_invalid') from None
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,256}', key):
        raise GenFailure('api_key_missing')
    return key


def _prompt(text: str) -> tuple[str, str]:
    match = re.fullmatch(r'\s*/?gen(?:@[A-Za-z0-9_]+)?\s+([\s\S]+)', text or '', flags=re.I)
    if not match:
        raise GenFailure('prompt_required')
    prompt = match.group(1).strip()
    model = 'qwen'
    for prefix in ('modelo=dalle3', '--dalle3'):
        if prompt.lower().startswith(prefix + ' '):
            prompt = prompt[len(prefix):].strip()
            model = 'dalle3'
            break
    if not prompt or len(prompt) > MAX_PROMPT or not any(c.isalpha() for c in prompt):
        raise GenFailure('prompt_invalid')
    return prompt, model


def _source_file(message):
    reply = getattr(message, 'reply_to_message', None)
    if reply is None:
        raise GenFailure('reply_image_required')
    photos = getattr(reply, 'photo', None)
    if photos:
        media = photos[-1]
        if getattr(media, 'file_size', 0) and media.file_size > MAX_INPUT:
            raise GenFailure('file_too_large')
        return media, 'image/jpeg'
    document = getattr(reply, 'document', None)
    if document is not None and getattr(document, 'mime_type', '') in MIME:
        if getattr(document, 'file_size', 0) and document.file_size > MAX_INPUT:
            raise GenFailure('file_too_large')
        return document, document.mime_type
    raise GenFailure('reply_image_required')


def _verified_image(data: bytes) -> str:
    if not isinstance(data, bytes) or not 128 <= len(data) <= MAX_OUTPUT:
        raise GenFailure('invalid_image_size')
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    raise GenFailure('invalid_image_content')


def _cdn_url(url: str) -> str:
    if not isinstance(url, str) or len(url) > 2000:
        raise GenFailure('invalid_result_url')
    parsed = urlsplit(url)
    try:
        accepted = (parsed.scheme == 'https' and parsed.hostname in ALLOWED_CDN
                    and parsed.port in (None, 443) and not parsed.username
                    and not parsed.password and bool(parsed.path))
    except ValueError:
        accepted = False
    if not accepted:
        raise GenFailure('untrusted_result_url')
    return url


class Runtime:
    def __init__(self, app, service):
        self.app = app
        self.service = service
        self.bot = service.bot
        self.data_dir = Path(service.config.data_dir)
        self.slot = asyncio.Semaphore(1)  # defense in depth: only one provider operation
        self.queue = SerialQueue('gen', max_pending=MAX_JOBS)
        self.active = set()
        self.by_actor = {}
        self.tasks = set()  # preserved for older status integrations
        self.seen = {}
        self.rate_limited_until = 0.0
        # HTTP is scoped per request: no global client or shutdown hook is
        # required, so future BEHANC startup variants remain compatible.

    @staticmethod
    def _client():
        return httpx.AsyncClient(
            trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(connect=10, read=195, write=45, pool=5),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2,
                                keepalive_expiry=15))

    async def allowed(self, update) -> bool:
        chat = update.effective_chat
        if chat is None:
            return False
        if chat.type == 'private':
            return True
        if chat.type not in ('group', 'supergroup'):
            return False
        for obj, name in ((getattr(self.service, 'multigroup', None), 'is_allowed'),
                          (getattr(self.service, 'behanc62', None), 'allowed')):
            func = getattr(obj, name, None)
            if callable(func):
                result = func(chat.id)
                if asyncio.iscoroutine(result):
                    result = await result
                return bool(result)
        primary = getattr(getattr(getattr(self.service, 'voice', None), 'cfg', None), 'chat_id', None)
        if chat.id == primary:
            return True
        try:
            async with asyncio.timeout(3):
                row = await self.service.db.group(chat.id)
            return bool(row and row.get('active', 1))
        except (AttributeError, TimeoutError):
            return False

    async def handle(self, update, context):
        try:
            await self.admit(update)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('gen admission_error=%s', type(exc).__name__)
        raise ApplicationHandlerStop

    async def admit(self, update):
        message, user = update.effective_message, update.effective_user
        if not message or not user or user.is_bot or not await self.allowed(update):
            return
        try:
            prompt, model = _prompt(message.text)
            media, mime = _source_file(message)
            _read_key(self.data_dir)
        except GenFailure as exc:
            await self._error(message, exc.code)
            return
        if time.monotonic() < self.rate_limited_until:
            await self._error(message, 'rate_limited',
                              retry_after=max(1, int(self.rate_limited_until-time.monotonic())))
            return
        actor = (message.chat_id, user.id)
        token = (message.chat_id, message.message_id)
        now = time.monotonic()
        if len(self.seen) > 1000:
            self.seen = {k: t for k, t in self.seen.items() if now - t <= 600}
        if token in self.seen:
            return
        # Every accepted request enters one per-module FIFO. /tts has its own
        # independent worker, so one TTS and one GEN can run simultaneously.
        if self.by_actor.get(actor, 0) >= 2:
            await self._error(message, 'busy')
            return
        try:
            position = self.queue.submit(
                lambda: self._perform(message, actor, media, mime, prompt, model, now))
        except (QueueFullError, QueueClosedError):
            await self._error(message, 'busy')
            return
        self.seen[token] = now
        self.by_actor[actor] = self.by_actor.get(actor, 0) + 1
        LOG.info('gen queued chat=%s request=%s position=%s', message.chat_id, message.message_id, position)

    async def _request(self, client: httpx.AsyncClient, raw: bytes, mime: str,
                       prompt: str, model: str, key: str):
        url = DALLE_URL if model == 'dalle3' else EDIT_URL
        fields = {'apikey': key, 'url': '', 'prompt': prompt}
        if model == 'dalle3':
            fields.update({'image2': '', 'url2': ''})
        try:
            response = await client.post(url, data=fields,
                                         files={'image': ('source'+MIME[mime], raw, mime)})
        except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError):
            raise GenFailure('provider_network') from None
        if response.status_code == 429:
            retry = response.headers.get('Retry-After')
            try:
                retry = max(1, min(3600, int(float(retry))))
            except (TypeError, ValueError):
                retry = None
            raise GenFailure('rate_limited', retry)
        if response.status_code == 403:
            raise GenFailure('provider_forbidden')
        if response.status_code == 503:
            raise GenFailure('provider_maintenance')
        if response.status_code >= 400:
            raise GenFailure('provider_http_'+str(response.status_code))
        if len(response.content) > 200_000:
            raise GenFailure('provider_json_too_large')
        try:
            obj = response.json()
        except ValueError:
            raise GenFailure('provider_invalid_json') from None
        if not isinstance(obj, dict) or obj.get('status') is not True:
            raise GenFailure('provider_rejected')
        result_url = obj.get('download_url') if model == 'dalle3' else obj.get('imagem')
        if not isinstance(result_url, str):
            result_url = obj.get('imagem') or obj.get('download_url')
        # The provider already hosts the output on a trusted public CDN.
        # Prefer Telegram server-side fetch to avoid an extra user-device
        # download + large upload. Fall back only on explicit BadRequest.
        return _cdn_url(result_url)

    async def _download_result(self,client,validated_url):
        try:
            async with client.stream('GET',validated_url) as r:
                if r.status_code!=200:
                    raise GenFailure('result_http_'+str(r.status_code))
                if r.headers.get('content-length') and int(r.headers['content-length'])>MAX_OUTPUT:
                    raise GenFailure('result_too_large')
                chunks=[];total=0
                async for piece in r.aiter_bytes(65536):
                    total+=len(piece)
                    if total>MAX_OUTPUT:raise GenFailure('result_too_large')
                    chunks.append(piece)
            blob=b''.join(chunks)
            return blob,_verified_image(blob)
        except (httpx.TimeoutException,httpx.NetworkError,httpx.ProtocolError):
            raise GenFailure('result_download_failure') from None

    async def _perform(self,message,actor,media,mime,prompt,model,queued_at):
        started=time.monotonic()
        stages={'queue_ms':round((started-queued_at)*1000),'source_ms':0,'api_ms':0,'download_ms':0,'telegram_ms':0}
        try:
            async with self.slot:
                # Queue delay is measured before the provider slot.
                pause=self.rate_limited_until-time.monotonic()
                if pause>0:
                    await asyncio.sleep(pause)
                key=_read_key(self.data_dir)
                mark=time.monotonic()
                telegram_file=await self.bot.get_file(media.file_id,connect_timeout=8,read_timeout=12)
                raw=bytes(await telegram_file.download_as_bytearray(read_timeout=45,connect_timeout=8))
                stages['source_ms']=round((time.monotonic()-mark)*1000)
                actual_mime=_verified_image(raw)
                if len(raw)>MAX_INPUT:raise GenFailure('file_too_large')
                sender=getattr(message,'from_user',None)
                fields={'chat_id':message.chat_id,
                        'request_message_id':message.message_id,
                        'requester_id':getattr(sender,'id',None),
                        'requester_name':getattr(sender,'full_name','') or '',
                        'requester_username':getattr(sender,'username',None),
                        'thread_id':getattr(message,'message_thread_id',None),
                        'tracker':getattr(self.service,'behanc_delivery_tracker',None),
                        'connect_timeout':10,'read_timeout':35,'write_timeout':100,'pool_timeout':10}
                async with self._client() as client:
                    mark=time.monotonic()
                    cdn_url=await self._request(client,raw,actual_mime,prompt,model,key)
                    stages['api_ms']=round((time.monotonic()-mark)*1000)
                    # Do not automatically repeat on timeout: Telegram may have
                    # already delivered the photo, which would create duplicates.
                    mark=time.monotonic()
                    try:
                        await send_with_recovery(self.bot,'send_photo',photo=cdn_url,**fields)
                        stages['telegram_ms']=round((time.monotonic()-mark)*1000)
                        delivery='telegram_url'
                    except BadRequest as e:
                        # Only a definite synchronous rejection justifies a retry
                        # as uploaded bytes. Do not log exception strings/URLs.
                        LOG.info('gen cdn delivery rejected kind=%s',type(e).__name__)
                        mark=time.monotonic()
                        output,result_type=await self._download_result(client,cdn_url)
                        stages['download_ms']=round((time.monotonic()-mark)*1000)
                        buf=io.BytesIO(output);buf.name='behanc'+MIME[result_type]
                        mark=time.monotonic()
                        if result_type in ('image/jpeg','image/png') and len(output)<=9_500_000:
                            await send_with_recovery(self.bot,'send_photo',photo=buf,**fields)
                        else:
                            await send_with_recovery(self.bot,'send_document',document=buf,**fields)
                        stages['telegram_ms']=round((time.monotonic()-mark)*1000)
                        delivery='upload_fallback'
            LOG.info('gen delivered chat=%s request=%s model=%s seconds=%.2f route=%s stages=%s',
                     message.chat_id,message.message_id,model,time.monotonic()-started,
                     delivery,stages)
        except asyncio.CancelledError:raise
        except GenFailure as exc:
            if exc.code=='rate_limited' and exc.retry_after is not None:
                self.rate_limited_until=max(self.rate_limited_until,time.monotonic()+exc.retry_after)
            LOG.warning('gen failed chat=%s request=%s code=%s elapsed=%.2f stages=%s',
                        message.chat_id,message.message_id,exc.code,time.monotonic()-started,stages)
            await self._error(message,exc.code,retry_after=exc.retry_after)
        except Exception as exc:
            LOG.warning('gen failed chat=%s request=%s exception=%s stages=%s',
                        message.chat_id,message.message_id,type(exc).__name__,stages)
            await self._error(message,'unexpected_failure')
        finally:
            self.active.discard(actor)
            count = self.by_actor.get(actor, 0) - 1
            if count > 0:
                self.by_actor[actor] = count
            else:
                self.by_actor.pop(actor, None)

    async def _error(self, message, code, retry_after=None):
        # Silent during successful processing. Errors receive one concise reply.
        public = {
            'reply_image_required': 'Responda a uma imagem com /gen e a descrição.',
            'prompt_required': 'Informe a descrição após /gen.',
            'prompt_invalid': 'Descrição inválida ou muito extensa.',
            'file_too_large': 'Imagem acima do limite de 20 MB do Telegram.',
            'api_key_missing': 'O editor de imagem não está configurado.',
            'busy': 'Fila de edição ocupada. Tente novamente depois.',
            'rate_limited': 'O editor atingiu o limite de requisições.',
            'provider_forbidden': 'A chave da API foi recusada ou está sem usos.',
            'provider_maintenance': 'O editor está em manutenção.',
            'provider_rejected': 'O editor não conseguiu processar a imagem.',
        }
        reason = public.get(code, 'Não foi possível concluir a edição.')
        if code == 'rate_limited' and retry_after:
            reason += ' Tente novamente em %s segundos.' % retry_after
        try:
            sender=getattr(message,'from_user',None)
            await send_with_recovery(self.bot,'send_message',
                chat_id=message.chat_id,request_message_id=message.message_id,
                requester_id=getattr(sender,'id',None),
                requester_name=getattr(sender,'full_name',''),
                requester_username=getattr(sender,'username',None),
                thread_id=getattr(message,'message_thread_id',None),
                tracker=getattr(self.service,'behanc_delivery_tracker',None),
                text=reason)
        except Exception as exc:
            LOG.info('gen error_notice_failed=%s', type(exc).__name__)


def install(app, service):
    if getattr(service, 'behanc_gen', None) is not None:
        return service.behanc_gen
    # A second handler for /gen could silently swallow requests. Refuse it.
    for group, handlers in list(app.handlers.items()):
        for handler in handlers:
            if 'gen' in set(getattr(handler, 'commands', ())):
                raise RuntimeError('gen_handler_conflict')
    runtime = Runtime(app, service)
    app.add_handler(CommandHandler('gen', runtime.handle, block=True), group=GROUP)
    service.behanc_gen = runtime
    LOG.info('gen installed: Qwen image edit; serial provider queue; no chat progress')
    return runtime


async def close(service):
    runtime = getattr(service, 'behanc_gen', None)
    if runtime is None:
        return
    await runtime.queue.close()
    tasks = list(runtime.tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    runtime.tasks.clear()
    runtime.active.clear()
    runtime.by_actor.clear()
    runtime.seen.clear()
