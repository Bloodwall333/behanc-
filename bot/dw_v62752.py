"""Media Guard /dw: downloads isolados; nunca interfere no worker de voz.

Usa um extrator isolado derivado do link_worker em subprocesso com prioridade
baixa, valida duração e arquivo final, informa progresso e entrega sem legenda.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import tempfile
import time

from telegram.error import TelegramError
from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, InlineQueryResultArticle,
                      InputMediaDocument, InputMediaPhoto, InputMediaVideo, InputTextMessageContent)
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, ChosenInlineResultHandler, CommandHandler, InlineQueryHandler
import re
import secrets
from urllib.parse import urlparse

from .link_media import safe_link, MediaResult
from .network_safety import child_environment
from .download_large_v6254 import BOT_SINGLE_UPLOAD_LIMIT, EphemeralMTProtoSender
from .mtproto_send_recovery_v6271 import ResilientMTProtoSender

LOG = logging.getLogger('media_guard.dw_v62752')
MiB = 1024 * 1024
_MAX_SECONDS = 1200
_MIN_FREE = 320 * MiB
_SLOT = asyncio.Lock()
_RECENT: dict[tuple[int, int], float] = {}


def _dw_python(work_root: Path) -> str:
    """Extrator opcional em ambiente isolado, sem atualizar o yt-dlp de /screen."""
    chosen = os.getenv('MG53_DW_PYTHON', '').strip()
    if chosen:
        candidate = Path(chosen)
        if not (candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK)):
            raise DownloadFailure('invalid downloader interpreter · check MG53_DW_PYTHON')
        return str(candidate)
    optional = work_root / '.dw_env' / 'bin' / 'python'
    return str(optional) if optional.is_file() else os.sys.executable


def _source_failure(message: str, *, tiktok: bool = False) -> str:
    """Converte falha técnica em resposta curta sem vazar URLs de mídia assinadas."""
    source = message.casefold()
    if any(word in source for word in ('login required', 'sign in', 'private video', 'video is private', 'video unavailable', 'not available in your country')):
        return 'video is private, removed or region locked'
    if '429' in source or 'too many requests' in source:
        return 'source rate limited · try again later'
    if any(word in source for word in ('rehydration', 'extract webpage video', 'extract video data', 'js challenge', 'challenge page', 'unexpected response from webpage')):
        return 'TikTok did not release this video · check it is public'
    if any(word in source for word in ('403 forbidden', 'http error 403', 'access denied')):
        return 'source refused access (HTTP 403) · the link may need a login'
    if any(word in source for word in ('unsupported url', 'no video formats', 'requested format is not available')):
        return 'no usable video format in this link'
    if any(word in source for word in ('temporary failure', 'timed out', 'connection reset')):
        return 'cannot reach the source · try again'
    if 'exceeds' in source and 'duration' in source:
        return 'video is over 20 minutes'
    if tiktok:
        return 'could not get this TikTok video · check it is public'
    return 'could not get a video file from this link'


class DownloadFailure(Exception):
    pass


def _progress_text(done: int, total: int | None, speed: float | None, eta: float | None) -> str:
    """Texto curto atualizado a intervalos moderados para não exceder o rate limit."""
    if total and total > 0:
        pct = max(0.0, min(100.0, done * 100.0 / total))
        cells = round(pct / 10)
        bar = '[' + '#' * cells + '-' * (10 - cells) + ']'
        headline = f'DW | Download\n{bar} {pct:.1f}%'
        count = f'{done / MiB:.1f}/{total / MiB:.1f} MiB'
    else:
        headline = 'DW | Download\nRecebendo arquivo'
        count = f'{done / MiB:.1f} MiB'
    rate = f' | {speed / MiB:.2f} MiB/s' if speed and speed > 0 else ''
    remain = f' | {int(eta)}s restantes' if isinstance(eta, (int, float)) and eta >= 0 else ''
    return headline + '\n' + count + rate + remain


def _valid_record(record: dict, base: Path, max_bytes: int) -> tuple[Path, int | None]:
    if not isinstance(record, dict) or record.get('stage') != 'result':
        raise DownloadFailure('no video returned')
    candidates = record.get('items') or []
    if not candidates and record.get('path'):
        candidates = [record]
    if not isinstance(candidates, list) or len(candidates) != 1:
        raise DownloadFailure('the link must point to one video')
    item = candidates[0]
    media = Path(item['path']).resolve()
    if not media.is_relative_to(base.resolve()) or media.is_symlink() or not media.is_file():
        raise DownloadFailure('invalid downloader path')
    size = media.stat().st_size
    if not 0 < size <= max_bytes:
        raise DownloadFailure('Arquivo fora do limite de tamanho.')
    if media.suffix.lower() not in {'.mp4', '.mkv', '.mov', '.webm'}:
        raise DownloadFailure('not a supported video')
    duration = item.get('duration')
    try:
        duration = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration = None
    if duration is not None and duration > _MAX_SECONDS + 0.5:
        raise DownloadFailure('video is over 20 minutes')
    return media, duration


async def _probe_duration(path: Path) -> float | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1', str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=18)
        duration = float(stdout.decode().strip())
        return duration if 0 < duration < 1e7 else None
    except (OSError, ValueError, asyncio.TimeoutError):
        return None


async def _download(url: str, folder: Path, *, max_bytes: int, status, on_pct=None) -> tuple[Path, int | None]:
    """Captura os eventos estruturados do link_worker com cancelamento seguro."""
    work_root = Path(__file__).resolve().parent.parent
    command = [
        _dw_python(work_root), '-m', 'bot.dw_worker_v62752', '--single-video',
        '--url', url, '--output', str(folder), '--max-bytes', str(max_bytes),
        '--max-seconds', str(_MAX_SECONDS), '--max-items', '1',
        '--max-total-bytes', str(max_bytes),
    ]
    # Evitar preexec_fn no processo multithread do PyTgCalls/NTgCalls.
    # nice atribui menor prioridade somente ao downloader filho.
    nice = shutil.which('nice')
    if nice:
        command = [nice, '-n', '10', *command]
    process = await asyncio.create_subprocess_exec(
        *command, cwd=str(work_root), env=child_environment(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    record = None
    is_tiktok = 'tiktok.com' in url.split('/')[2].lower()
    last_progress = 0.0
    last_activity = time.monotonic()
    last_error = ''
    async def stderr_watch():
        nonlocal last_error
        while line := await process.stderr.readline():
            last_error = line.decode('utf-8', 'replace').strip()[-200:]
    stderr_task = asyncio.create_task(stderr_watch())
    try:
        deadline = time.monotonic() + 25 * 60
        while True:
            if time.monotonic() > deadline:
                raise DownloadFailure('O download excedeu o limite de tempo.')
            if time.monotonic() - last_activity > 90:
                raise DownloadFailure('A origem parou de transmitir dados.')
            try:
                raw = await asyncio.wait_for(process.stdout.readline(), timeout=8)
            except asyncio.TimeoutError:
                continue
            if not raw:
                break
            if len(raw) > 20000:
                continue
            try:
                event = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            kind = event.get('stage')
            if kind == 'error':
                last_error = str(event.get('message') or '')[:220]
            elif kind == 'result':
                record = event
                last_activity = time.monotonic()
            elif kind in ('processing', 'downloading', 'identified', 'retry'):
                # Em downloads grandes, o download pode ficar sem % conhecido.
                if kind == 'downloading':
                    done = int(event.get('downloaded') or 0)
                    total = event.get('total')
                    last_activity = time.monotonic()
                    if on_pct is not None:
                        if total:
                            await on_pct(min(90.0, done * 90.0 / max(1, int(total))))
                        continue
                    if time.monotonic() - last_progress >= 2.2:
                        last_progress = time.monotonic()
                        try:
                            await status.edit_text(_progress_text(done, total, event.get('speed'), event.get('eta')))
                        except TelegramError:
                            pass
                else:
                    last_activity = time.monotonic()
                    if on_pct is not None:
                        if kind == 'processing':
                            await on_pct(90)
                        continue
                    if kind == 'processing':
                        with contextlib.suppress(TelegramError):
                            await status.edit_text('download done · sending')
                    elif kind == 'retry':
                        with contextlib.suppress(TelegramError):
                            await status.edit_text('DW | ' + str(event.get('message') or 'retrying')[:110])
        rc = await asyncio.wait_for(process.wait(), timeout=15)
        if rc or record is None:
            LOG.warning('DW extractor failed | rc=%s | class=%s | detail=%s',
                        rc, 'tiktok' if is_tiktok else 'other', (last_error or 'unknown')[:250])
            raise DownloadFailure(_source_failure(last_error, tiktok=is_tiktok))
        path, duration = _valid_record(record, folder, max_bytes)
        measured = await _probe_duration(path)
        if measured is not None and measured > _MAX_SECONDS + 0.5:
            raise DownloadFailure('video is over 20 minutes')
        # Mídias sem duração verificável são rejeitadas, não bypass do limite.
        if measured is None and duration is None:
            raise DownloadFailure('could not check the video length')
        return path, measured or duration
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(stderr_task, timeout=3)


class _UploadNotice:
    def __init__(self, msg):
        self.msg = msg
        self.last = 0.0
    async def sending(self, *, kind, item_index, total_items, bytes_done=0,
                      bytes_total=None, speed=None, eta=None, force=False):
        now = time.monotonic()
        if not force and now - self.last < 2.5:
            return
        self.last = now
        with contextlib.suppress(TelegramError):
            await self.msg.edit_text('download sending to the group\n' +
                _progress_text(bytes_done, bytes_total, speed, eta).replace('DW | Download\n', ''))


class _PctNotice:
    """Maps MTProto upload bytes to 90..100 for /via."""
    def __init__(self, on_pct):
        self.on_pct = on_pct
    async def sending(self, *, bytes_done=0, bytes_total=None, **_):
        if bytes_total:
            await self.on_pct(90 + 10.0 * bytes_done / bytes_total)


class _Percent:
    """Edits one message with a bare monotonic integer, max one edit per 1.5 s."""
    def __init__(self, msg, gap: float = 1.5):
        self.msg, self.gap, self.shown, self.last = msg, gap, 0, 0.0
    async def __call__(self, value):
        value = max(self.shown, min(100, int(value)))
        now = time.monotonic()
        if value == self.shown or now - self.last < self.gap:
            return
        self.last = now
        self.shown = value
        with contextlib.suppress(TelegramError):
            await self.msg.edit_text(str(value))


async def _send_video(bot, chat_id: int, path: Path, status, *, thread_id=None,
                      caption: str = '', reply_to=None, on_pct=None):
    """Envia uma única vez. Falhas ambíguas não são reenviadas automaticamente."""
    options = {'chat_id': chat_id}
    if thread_id is not None:
        options['message_thread_id'] = thread_id
    size = path.stat().st_size
    if size <= BOT_SINGLE_UPLOAD_LIMIT:
        if on_pct is None:
            await status.edit_text('download sending video')
        else:
            await on_pct(95)
        if caption:
            options['caption'] = caption
        if reply_to is not None:
            options['reply_to_message_id'] = reply_to
            options['allow_sending_without_reply'] = True
        with path.open('rb') as stream:
            if path.suffix.lower() == '.mp4':
                return await bot.send_video(video=stream, supports_streaming=True,
                                            read_timeout=120, write_timeout=180, **options)
            return await bot.send_document(document=stream, filename=path.name,
                                           read_timeout=120, write_timeout=180, **options)
    if os.getenv('DOWNLOAD_MTProto_ENABLED', '1') == '0':
        raise DownloadFailure('uploads over 45 MiB are off')
    item = MediaResult(path, 'video', 'Video', '', size)
    async with ResilientMTProtoSender(EphemeralMTProtoSender) as sender:
        # Sem legenda, sem mensagem adicional; vídeo é publicado no chat original.
        return await sender.send(chat_id=chat_id, item=item, caption=caption,
                                 notice=_PctNotice(on_pct) if on_pct else _UploadNotice(status), index=1, total=1,
                                 thread_id=thread_id)


def _cleanup_old_recent(now: float):
    if len(_RECENT) > 2000:
        for k, v in list(_RECENT.items()):
            if now-v > 300:
                _RECENT.pop(k, None)


def register(app, service):
    """Registrador isolado, sem alterar handlers de voz e comandos existentes."""
    async def dw(update, context):
        chat = update.effective_chat
        user = update.effective_user
        msg = update.effective_message
        if not (chat and user and msg and chat.type in ('group', 'supergroup')):
            return
        if chat.id != service.voice.cfg.chat_id:
            return
        if os.getenv('MG52_DW_ADMIN_ONLY', '1') != '0':
            try:
                await service.require_admin(user.id, chat.id)
            except (PermissionError, ValueError):
                await msg.get_bot().send_message(chat.id, 'admins only')
                return
        if len(context.args) != 1:
            await msg.get_bot().send_message(chat.id, '/dw link\ne.g. /dw https://site.com/video')
            return
        try:
            url = safe_link(context.args[0])
        except ValueError:
            await msg.get_bot().send_message(chat.id, '/dw link\nneeds a public https link')
            return
        now = time.monotonic()
        _cleanup_old_recent(now)
        key = (chat.id, user.id)
        if now-_RECENT.get(key, -1e6) < 30:
            await msg.get_bot().send_message(chat.id, 'wait a moment before the next download')
            return
        if _SLOT.locked():
            await msg.get_bot().send_message(chat.id, 'another download is running')
            return
        _RECENT[key] = now
        notice = await msg.get_bot().send_message(chat.id, 'checking the link...')
        thread_id = getattr(msg, 'message_thread_id', None)

        async def job():
            async with _SLOT:
                try:
                    root = service.config.data_dir
                    root.mkdir(parents=True, exist_ok=True)
                    available = shutil.disk_usage(root).free
                    if available < _MIN_FREE + 40*MiB:
                        raise DownloadFailure('Pouco armazenamento livre para um download seguro.')
                    budget = min(768*MiB, available-_MIN_FREE)
                    with tempfile.TemporaryDirectory(prefix='link_delivery_dw52_', dir=str(root)) as tmp:
                        path, duration = await _download(url, Path(tmp), max_bytes=budget, status=notice)
                        if duration is not None and duration > _MAX_SECONDS:
                            raise DownloadFailure('video is over 20 minutes')
                        await _send_video(context.bot, chat.id, path, notice, thread_id=thread_id)
                    # Apagar mensagens somente após confirmação da API de envio.
                    with contextlib.suppress(TelegramError):
                        await notice.delete()
                    with contextlib.suppress(TelegramError):
                        await msg.delete()
                    LOG.info('DW | delivered | chat=%s | requester=%s', chat.id, user.id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.exception('DW delivery failed | class=%s', type(exc).__name__)
                    message = (str(exc) if isinstance(exc, DownloadFailure) else
                               'download or upload failed · check the link and bot permissions')
                    with contextlib.suppress(TelegramError):
                        await notice.edit_text('DW | ' + message[:260])
        context.application.create_task(job(), name=f'mg52_dw_{chat.id}_{msg.message_id}')
    async def via(update, context):
        chat, user, msg = update.effective_chat, update.effective_user, update.effective_message
        if not (chat and user and msg and chat.type in ('group', 'supergroup')):
            return
        if chat.id != service.voice.cfg.chat_id:
            return
        bot = msg.get_bot()
        async def say(text):
            with contextlib.suppress(TelegramError):
                await bot.send_message(chat.id, text, reply_to_message_id=msg.message_id,
                                       allow_sending_without_reply=True)
        # /via is open to every member; the shared one-download lock keeps it light.
        raw = context.args[0] if context.args else ''
        if not raw and msg.reply_to_message:
            words = (msg.reply_to_message.text or msg.reply_to_message.caption or '').split()
            raw = next((w for w in words if w.startswith(('http://', 'https://'))), '')
        try:
            url = safe_link(raw)
        except ValueError:
            await say('/via link\n\nor reply to a message with a link')
            return
        now = time.monotonic()
        _cleanup_old_recent(now)
        key = (chat.id, user.id)
        if now - _RECENT.get(key, -1e6) < 30:
            await say('easy, wait a few seconds')
            return
        if _SLOT.locked():
            await say('one download at a time\n\ntry again in a bit')
            return
        _RECENT[key] = now
        try:
            notice = await bot.send_message(chat.id, '0', reply_to_message_id=msg.message_id,
                                            allow_sending_without_reply=True)
        except TelegramError:
            return
        pct = _Percent(notice)
        thread_id = getattr(msg, 'message_thread_id', None)

        async def job():
            async with _SLOT:
                try:
                    root = service.config.data_dir
                    root.mkdir(parents=True, exist_ok=True)
                    available = shutil.disk_usage(root).free
                    if available < _MIN_FREE + 40*MiB:
                        raise DownloadFailure('storage')
                    budget = min(768*MiB, available-_MIN_FREE)
                    with tempfile.TemporaryDirectory(prefix='link_delivery_via_', dir=str(root)) as tmp:
                        path, _ = await _download(url, Path(tmp), max_bytes=budget, status=notice, on_pct=pct)
                        await _send_video(context.bot, chat.id, path, notice, thread_id=thread_id,
                                          reply_to=msg.message_id, on_pct=pct)
                    with contextlib.suppress(TelegramError):
                        await notice.delete()
                    LOG.info('VIA | delivered | chat=%s | requester=%s', chat.id, user.id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.warning('VIA failed | %s: %s', type(exc).__name__, str(exc)[:200])
                    with contextlib.suppress(TelegramError):
                        await notice.delete()
                    why = str(exc).lower() if isinstance(exc, DownloadFailure) else ''
                    if 'storage' in why:
                        tail = 'not enough free space right now'
                    elif '20 minutes' in why:
                        tail = 'it is over 20 minutes'
                    elif 'limit' in why or 'size' in why:
                        tail = 'file is too big'
                    else:
                        tail = 'link might be private or dead'
                    await say("couldn't grab that one\n\n" + tail)
        context.application.create_task(job(), name=f'via_{chat.id}_{msg.message_id}')
    app.add_handler(CommandHandler('dw', dw))
    app.add_handler(CommandHandler('via', via))
    _register_inline(app, service)


_LINK_RE = re.compile(r'https?://\S+')
_PENDING: dict[str, tuple[str, float]] = {}
_INFLIGHT: set[int] = set()
_FAIL = "couldn't grab that one\n\nlink might be private or dead"
_PHOTO = ('.jpg', '.jpeg', '.png', '.webp')


class _InlinePercent(_Percent):
    def __init__(self, bot, inline_id, gap: float = 1.5):
        super().__init__(None, gap)
        self.bot, self.inline_id = bot, inline_id
    async def __call__(self, value):
        value = max(self.shown, min(100, int(value)))
        now = time.monotonic()
        if value == self.shown or now - self.last < self.gap:
            return
        self.last, self.shown = now, value
        with contextlib.suppress(TelegramError):
            await self.bot.edit_message_text(str(value), inline_message_id=self.inline_id,
                                             reply_markup=_MARKUP)


_MARKUP = InlineKeyboardMarkup([[InlineKeyboardButton('via behanc', callback_data='via:noop')]])


def _register_inline(app, service):
    async def on_query(update, context):
        q = update.inline_query
        if not q:
            return
        m = _LINK_RE.search(q.query or '')
        url = None
        if m:
            with contextlib.suppress(ValueError):
                url = safe_link(m.group(0))
        if not url:
            res = [InlineQueryResultArticle(id='hint', title='paste a link',
                   input_message_content=InputTextMessageContent('paste a link after the bot name'))]
        else:
            now = time.monotonic()
            for k, (_, t) in list(_PENDING.items()):
                if now - t > 600:
                    _PENDING.pop(k, None)
            rid = secrets.token_urlsafe(12)
            _PENDING[rid] = (url, now)
            res = [InlineQueryResultArticle(id=rid, title='download',
                   description=urlparse(url).hostname or url,
                   input_message_content=InputTextMessageContent('0'),
                   reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('via behanc', callback_data='via:go:' + rid)]]))]
        with contextlib.suppress(TelegramError):
            await q.answer(res, cache_time=0, is_personal=True)

    async def on_chosen(update, context):
        r = update.chosen_inline_result
        if not r or not r.inline_message_id:
            return
        LOG.info('VIA inline | chosen | requester=%s', r.from_user.id)
        await start(context, r.result_id, r.from_user.id, r.inline_message_id)

    async def on_go(update, context):
        # Fallback start: works even when @BotFather inline feedback is off.
        q = update.callback_query
        with contextlib.suppress(TelegramError):
            await q.answer()
        if q.inline_message_id:
            await start(context, q.data.split(':', 2)[2], q.from_user.id, q.inline_message_id)

    async def start(context, rid, uid, iid):
        entry = _PENDING.pop(rid, None)
        if not entry:
            return  # already started (chosen and tap both arrive) or expired
        url, bot = entry[0], context.bot

        async def fail(text=_FAIL):
            with contextlib.suppress(TelegramError):
                await bot.edit_message_text(text, inline_message_id=iid, reply_markup=None)
        if uid in _INFLIGHT:
            await fail("one at a time\n\nwait for your last download")
            return
        _INFLIGHT.add(uid)
        pct = _InlinePercent(bot, iid)

        async def job():
            try:
                async with _SLOT:
                    root = service.config.data_dir
                    root.mkdir(parents=True, exist_ok=True)
                    available = shutil.disk_usage(root).free
                    if available < _MIN_FREE + 40*MiB:
                        raise DownloadFailure('storage')
                    budget = min(768*MiB, available-_MIN_FREE)
                    with tempfile.TemporaryDirectory(prefix='link_delivery_inl_', dir=str(root)) as tmp:
                        path, _ = await _download(url, Path(tmp), max_bytes=budget, status=None, on_pct=pct)
                        if path.stat().st_size > BOT_SINGLE_UPLOAD_LIMIT:
                            # shortcut: MTProto path returns no Bot API file_id, so big files stay /via-only.
                            raise DownloadFailure('size')
                        await pct(95)
                        store = int(os.getenv('BEHANC_VIA_STORAGE_CHAT') or service.voice.cfg.chat_id)
                        suffix = path.suffix.lower()
                        with path.open('rb') as f:
                            kw = dict(chat_id=store, disable_notification=True, read_timeout=120, write_timeout=180)
                            if suffix in _PHOTO:
                                sent = await bot.send_photo(photo=f, **kw)
                                media = InputMediaPhoto(sent.photo[-1].file_id)
                            elif suffix == '.mp4':
                                sent = await bot.send_video(video=f, supports_streaming=True, **kw)
                                media = InputMediaVideo(sent.video.file_id, supports_streaming=True)
                            else:
                                sent = await bot.send_document(document=f, filename=path.name, **kw)
                                media = InputMediaDocument(sent.document.file_id)
                    with contextlib.suppress(TelegramError):
                        await sent.delete()
                    await bot.edit_message_media(media=media, inline_message_id=iid, reply_markup=None)
                    LOG.info('VIA inline | delivered | requester=%s', uid)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning('VIA inline failed | %s: %s', type(exc).__name__, str(exc)[:200])
                why = str(exc).lower() if isinstance(exc, DownloadFailure) else ''
                if 'storage' in why:
                    await fail("couldn't grab that one\n\nnot enough free space right now")
                elif 'size' in why or 'limit' in why:
                    await fail("couldn't grab that one\n\nfile is too big for inline, use /via")
                else:
                    await fail()
            finally:
                _INFLIGHT.discard(uid)
        context.application.create_task(job(), name=f'via_inline_{uid}')

    async def on_noop(update, context):
        with contextlib.suppress(TelegramError):
            await update.callback_query.answer()

    async def check_inline(app_):
        with contextlib.suppress(Exception):
            me = await app_.bot.get_me()
            if not me.supports_inline_queries:
                LOG.warning('enable inline mode in @BotFather: /setinline, and /setinlinefeedback 100%%')

    app.add_handler(InlineQueryHandler(on_query))
    app.add_handler(ChosenInlineResultHandler(on_chosen))
    app.add_handler(CallbackQueryHandler(on_noop, pattern=r'^via:noop$'))
    app.add_handler(CallbackQueryHandler(on_go, pattern=r'^via:go:'), group=-2_000_000)
    prev = app.post_init

    async def post_init(app_):
        if prev:
            await prev(app_)
        await check_inline(app_)
    app.post_init = post_init
