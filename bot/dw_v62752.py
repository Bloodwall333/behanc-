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
from telegram.ext import CommandHandler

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
            raise DownloadFailure('Interpretador DW inválido; revise MG53_DW_PYTHON.')
        return str(candidate)
    optional = work_root / '.dw_env' / 'bin' / 'python'
    return str(optional) if optional.is_file() else os.sys.executable


def _source_failure(message: str, *, tiktok: bool = False) -> str:
    """Converte falha técnica em resposta curta sem vazar URLs de mídia assinadas."""
    source = message.casefold()
    if any(word in source for word in ('login required', 'sign in', 'private video', 'video is private', 'video unavailable', 'not available in your country')):
        return 'Vídeo privado, indisponível ou restrito nesta região.'
    if '429' in source or 'too many requests' in source:
        return 'A origem limitou as solicitações. Tente novamente mais tarde.'
    if any(word in source for word in ('rehydration', 'extract webpage video', 'extract video data', 'js challenge', 'challenge page', 'unexpected response from webpage')):
        return 'TikTok não liberou os dados do vídeo para extração. Verifique se está público e teste a versão atualizada do extrator DW.'
    if any(word in source for word in ('403 forbidden', 'http error 403', 'access denied')):
        return 'A origem recusou o acesso ao arquivo (HTTP 403). O link pode exigir autenticação ou bloquear extratores.'
    if any(word in source for word in ('unsupported url', 'no video formats', 'requested format is not available')):
        return 'Nenhum formato de vídeo compatível foi encontrado neste link.'
    if any(word in source for word in ('temporary failure', 'timed out', 'connection reset')):
        return 'Falha temporária de conexão na origem. Tente novamente.'
    if 'exceeds' in source and 'duration' in source:
        return 'Vídeo ultrapassa o limite de 20 minutos.'
    if tiktok:
        return 'Não foi possível obter o vídeo público do TikTok. Confira a disponibilidade e o diagnóstico do DW.'
    return 'Não foi possível extrair um arquivo de vídeo válido desta origem.'


class DownloadFailure(Exception):
    pass


def _progress_text(done: int, total: int | None, speed: float | None, eta: float | None) -> str:
    """Texto curto atualizado a intervalos moderados para não exceder o rate limit."""
    if total and total > 0:
        pct = max(0.0, min(100.0, done * 100.0 / total))
        cells = round(pct / 10)
        bar = '[' + '#' * cells + '-' * (10 - cells) + ']'
        headline = f'download\n{bar} {pct:.1f}%'
        count = f'{done / MiB:.1f}/{total / MiB:.1f} MiB'
    else:
        headline = 'download\nreceiving file'
        count = f'{done / MiB:.1f} MiB'
    rate = f' | {speed / MiB:.2f} MiB/s' if speed and speed > 0 else ''
    remain = f' | {int(eta)}s restantes' if isinstance(eta, (int, float)) and eta >= 0 else ''
    return headline + '\n' + count + rate + remain


def _valid_record(record: dict, base: Path, max_bytes: int) -> tuple[Path, int | None]:
    if not isinstance(record, dict) or record.get('stage') != 'result':
        raise DownloadFailure('Extractor não retornou um vídeo.')
    candidates = record.get('items') or []
    if not candidates and record.get('path'):
        candidates = [record]
    if not isinstance(candidates, list) or len(candidates) != 1:
        raise DownloadFailure('O link precisa resultar em apenas um vídeo.')
    item = candidates[0]
    media = Path(item['path']).resolve()
    if not media.is_relative_to(base.resolve()) or media.is_symlink() or not media.is_file():
        raise DownloadFailure('Caminho retornado pelo extrator é inválido.')
    size = media.stat().st_size
    if not 0 < size <= max_bytes:
        raise DownloadFailure('Arquivo fora do limite de tamanho.')
    if media.suffix.lower() not in {'.mp4', '.mkv', '.mov', '.webm'}:
        raise DownloadFailure('O resultado não é um vídeo suportado.')
    duration = item.get('duration')
    try:
        duration = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration = None
    if duration is not None and duration > _MAX_SECONDS + 0.5:
        raise DownloadFailure('Vídeos de mais de 20 minutos não são permitidos.')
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


async def _download(url: str, folder: Path, *, max_bytes: int, status) -> tuple[Path, int | None]:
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
                    if time.monotonic() - last_progress >= 2.2:
                        last_progress = time.monotonic()
                        try:
                            await status.edit_text(_progress_text(done, total, event.get('speed'), event.get('eta')))
                        except TelegramError:
                            pass
                else:
                    last_activity = time.monotonic()
                    if kind == 'processing':
                        with contextlib.suppress(TelegramError):
                            await status.edit_text('downloaded\npreparing upload…')
                    elif kind == 'retry':
                        with contextlib.suppress(TelegramError):
                            await status.edit_text(str(event.get('message') or 'retrying extraction…')[:110])
        rc = await asyncio.wait_for(process.wait(), timeout=15)
        if rc or record is None:
            LOG.warning('DW extractor failed | rc=%s | class=%s | detail=%s',
                        rc, 'tiktok' if is_tiktok else 'other', (last_error or 'unknown')[:250])
            raise DownloadFailure(_source_failure(last_error, tiktok=is_tiktok))
        path, duration = _valid_record(record, folder, max_bytes)
        measured = await _probe_duration(path)
        if measured is not None and measured > _MAX_SECONDS + 0.5:
            raise DownloadFailure('Vídeo excede 20 minutos.')
        # Mídias sem duração verificável são rejeitadas, não bypass do limite.
        if measured is None and duration is None:
            raise DownloadFailure('Não foi possível verificar a duração do vídeo.')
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
            await self.msg.edit_text('uploading\n' +
                _progress_text(bytes_done, bytes_total, speed, eta).replace('download\n', ''))


async def _send_video(bot, chat_id: int, path: Path, status, *, thread_id=None):
    """Envia uma única vez. Falhas ambíguas não são reenviadas automaticamente."""
    options = {'chat_id': chat_id}
    if thread_id is not None:
        options['message_thread_id'] = thread_id
    size = path.stat().st_size
    if size <= BOT_SINGLE_UPLOAD_LIMIT:
        await status.edit_text('uploading video…')
        with path.open('rb') as stream:
            if path.suffix.lower() == '.mp4':
                return await bot.send_video(video=stream, supports_streaming=True,
                                            read_timeout=120, write_timeout=180, **options)
            return await bot.send_document(document=stream, filename=path.name,
                                           read_timeout=120, write_timeout=180, **options)
    if os.getenv('DOWNLOAD_MTProto_ENABLED', '1') == '0':
        raise DownloadFailure('Envios maiores que 45 MiB estão desativados.')
    item = MediaResult(path, 'video', 'Video', '', size)
    async with ResilientMTProtoSender(EphemeralMTProtoSender) as sender:
        # Sem legenda, sem mensagem adicional; vídeo é publicado no chat original.
        return await sender.send(chat_id=chat_id, item=item, caption='',
                                 notice=_UploadNotice(status), index=1, total=1,
                                 thread_id=thread_id)


_FILE_IDS: dict[str, str] = {}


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
                await msg.get_bot().send_message(chat.id, 'admins only.')
                return
        if len(context.args) != 1:
            await msg.get_bot().send_message(chat.id, 'Uso: /dw https://site.com/video')
            return
        try:
            url = safe_link(context.args[0])
        except ValueError:
            await msg.get_bot().send_message(chat.id, 'send a valid public https link.')
            return
        now = time.monotonic()
        _cleanup_old_recent(now)
        key = (chat.id, user.id)
        if now-_RECENT.get(key, -1e6) < 30:
            await msg.get_bot().send_message(chat.id, 'wait a bit before the next one.')
            return
        if _SLOT.locked():
            await msg.get_bot().send_message(chat.id, 'another download is running.')
            return
        _RECENT[key] = now
        notice = await msg.get_bot().send_message(chat.id, 'checking the link…')
        thread_id = getattr(msg, 'message_thread_id', None)

        async def job():
            async with _SLOT:
                try:
                    cached = _FILE_IDS.get(url)
                    if cached:
                        with contextlib.suppress(TelegramError):
                            await context.bot.send_video(chat.id, cached, message_thread_id=thread_id)
                            await notice.delete()
                            return
                    root = service.config.data_dir
                    root.mkdir(parents=True, exist_ok=True)
                    available = shutil.disk_usage(root).free
                    if available < _MIN_FREE + 40*MiB:
                        raise DownloadFailure('Pouco armazenamento livre para um download seguro.')
                    budget = min(768*MiB, available-_MIN_FREE)
                    with tempfile.TemporaryDirectory(prefix='link_delivery_dw52_', dir=str(root)) as tmp:
                        path, duration = await _download(url, Path(tmp), max_bytes=budget, status=notice)
                        if duration is not None and duration > _MAX_SECONDS:
                            raise DownloadFailure('Vídeo excede 20 minutos.')
                        sent = await _send_video(context.bot, chat.id, path, notice, thread_id=thread_id)
                    video = getattr(sent, 'video', None)
                    if video is not None:
                        # shortcut: in-memory, lost on restart; persist if repeats matter across restarts
                        _FILE_IDS[url] = video.file_id
                        if len(_FILE_IDS) > 500:
                            _FILE_IDS.pop(next(iter(_FILE_IDS)))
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
                               'Falha no download ou envio. Verifique o link e as permissões do bot.')
                    with contextlib.suppress(TelegramError):
                        await notice.edit_text(message[:260])
        context.application.create_task(job(), name=f'mg52_dw_{chat.id}_{msg.message_id}')
    app.add_handler(CommandHandler('dw', dw))
