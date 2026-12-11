"""Bounded delivery helpers; never own or recycle the voice session."""
from __future__ import annotations
import asyncio
import logging
import os
import time
from dataclasses import replace

LOG = logging.getLogger('media_guard.media40')
_DELIVERY_GATE = asyncio.Lock()
_ACTIVE = set()
_WAITING = 0


def setting(name, default, low, high):
    try:
        return max(low, min(high, int(os.getenv(name, str(default)))))
    except (ValueError, TypeError):
        return default


class LatestEdit:
    """At most one pending edit and one latest value; no unbounded task queue."""
    def __init__(self, message):
        self.message = message
        self.pending = None
        self.task = None
        self.closed = False

    def submit(self, text):
        if self.closed:
            return
        self.pending = text
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(), name='mg40_progress_edit')

    async def _run(self):
        try:
            while self.pending is not None and not self.closed:
                text, self.pending = self.pending, None
                try:
                    async with asyncio.timeout(4):
                        await self.message.edit_text(text, connect_timeout=2,
                            pool_timeout=1, read_timeout=3, write_timeout=3)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.debug('MG40 progress unavailable: %s', type(exc).__name__)
                # A slow API cannot cause a burst of delayed edits.
                if self.pending is not None:
                    await asyncio.sleep(1)
        finally:
            self.task = None

    async def close(self):
        self.closed = True
        self.pending = None
        task = self.task
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def submit_notice(owner, message, text):
    editor = getattr(owner, '_mg40_editor', None)
    if editor is None:
        editor = owner._mg40_editor = LatestEdit(message)
    editor.submit(text)


async def close_notice(notice):
    for owner in (notice, getattr(notice, 'inner', None)):
        editor = getattr(owner, '_mg40_editor', None)
        if editor is not None:
            await editor.close()


async def sending(notice, *, kind, item_index, total_items, bytes_done=0,
                  bytes_total=None, speed=None, eta=None, force=False):
    from .link_media import human_size
    now = time.monotonic()
    if not force and now - notice.last_upload < 3:
        return
    notice.last_upload = now
    lines = [f'Download · Enviando {kind}', f'Item: {item_index}/{total_items}']
    if bytes_total:
        lines.extend((f'Progresso: {min(bytes_done / bytes_total * 100, 100):.1f}%',
                      f'Tamanho: {human_size(bytes_done)} / {human_size(bytes_total)}'))
    if speed:
        lines.append(f'Velocidade: {human_size(speed)}/s')
    if eta is not None:
        lines.append(f'ETA: {max(0, int(eta))}s')
    # Reuse inner's editor so download and upload never have competing edits.
    submit_notice(notice.inner, notice.message, '\n'.join(lines))


async def retrieve(source, url, folder, notice):
    """One wall-clock budget covers waiting for the existing workload and I/O."""
    from .link_media import LinkMediaError
    started = time.monotonic()
    timeout = setting('MG40_DOWNLOAD_TOTAL_SECONDS', 900, 120, 3600)
    try:
        async with asyncio.timeout(timeout):
            return await source.retrieve(url, folder, notice)
    except TimeoutError:
        raise LinkMediaError('O download excedeu o prazo total configurado. Nenhum envio foi repetido.') from None
    finally:
        LOG.info('MG40 timing | phase=retrieve | elapsed_ms=%d',
                 int((time.monotonic() - started) * 1000))


async def reconcile(source, original, url, folder, notice):
    """Keep acquired media if optional embedded-video recovery exceeds its budget."""
    from .download_reconcile_v6256 import reconcile_download
    from .link_media import MediaBatch
    started = time.monotonic()
    try:
        async with asyncio.timeout(setting('MG40_RECONCILE_SECONDS', 15, 5, 45)):
            return await reconcile_download(source, original, url, folder, notice)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        LOG.warning('MG40 reconciliation bounded | error=%s | acquired_media=retained', type(exc).__name__)
        notice.skipped.append('Recuperação adicional de vídeo indisponível; arquivos obtidos preservados.')
        if isinstance(original, MediaBatch):
            # MediaBatch differs between releases; keep the same data object.
            original.truncated = True
        return original
    finally:
        LOG.info('MG40 timing | phase=reconcile | elapsed_ms=%d',
                 int((time.monotonic() - started) * 1000))


async def bounded_delivery(handler, url, chat_id, notice, folder, deliver, *, thread_id=None):
    """Serialize heavy requests; duplicates and excess waiting fail explicitly."""
    global _WAITING
    key = (chat_id, url)
    if key in _ACTIVE:
        raise ValueError('Este link já está em processamento neste grupo.')
    if _WAITING >= 2:
        raise ValueError('Há downloads aguardando. Tente novamente após a entrega atual.')
    _ACTIVE.add(key)
    _WAITING += 1
    acquired = False
    started = time.monotonic()
    try:
        await notice({'stage': 'waiting', 'phase': 'queue', 'elapsed': 0}, force=True)
        try:
            async with asyncio.timeout(setting('MG40_DOWNLOAD_QUEUE_SECONDS', 25, 3, 90)):
                await _DELIVERY_GATE.acquire()
            acquired = True
        except TimeoutError:
            raise ValueError('A fila de downloads está ocupada. O pedido foi encerrado sem iniciar outro download.') from None
        _WAITING -= 1
        LOG.info('MG40 timing | phase=delivery_queue | elapsed_ms=%d',
                 int((time.monotonic() - started) * 1000))
        return await deliver(handler, url, chat_id, notice, folder, thread_id=thread_id)
    finally:
        if not acquired:
            _WAITING -= 1
        else:
            _DELIVERY_GATE.release()
        _ACTIVE.discard(key)
        await close_notice(notice)


async def send_once(awaitable):
    """Bound an upload, preserving the no-retry rule on uncertain acceptance."""
    started = time.monotonic()
    try:
        async with asyncio.timeout(setting('MG40_UPLOAD_TOTAL_SECONDS', 900, 60, 3600)):
            return await awaitable
    finally:
        LOG.info('MG40 timing | phase=upload | elapsed_ms=%d',
                 int((time.monotonic() - started) * 1000))


def tune_options(opts, *, screen):
    if screen:
        return opts
    # Lower CPU pressure in PRoot without altering formats, FPS or resolution.
    opts.update(socket_timeout=12, retries=1, fragment_retries=2,
                extractor_retries=1, continuedl=True,
                concurrent_fragment_downloads=2)
    opts['postprocessor_args'] = {'ffmpeg_i': ['-protocol_whitelist', 'file,pipe'],
                                 'ffmpeg_o': ['-threads', '2']}
    return opts


def terminal_source_error(reason):
    value = str(reason).lower()
    return any(x in value for x in ('http error 401', 'http error 403', 'http error 429',
        'http error 451', 'private video', 'private track', 'login required',
        'sign in to', 'not available in your country', 'geo restricted', 'drm'))
