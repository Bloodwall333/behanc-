"""MediaGuard 6.25.4: safe large-public-media delivery without transcoding.

The existing HTTP/yt-dlp retrieval pipeline remains responsible for URL/DNS
validation and source access. This module only adjusts its download-specific
limits and selects the appropriate Telegram delivery transport.

MTProto authenticates a new ephemeral *bot* client. The voice user's MTProto
session is never read or modified. Nothing here bypasses login or DRM.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import time
from contextlib import AsyncExitStack, ExitStack
from pathlib import Path

from telegram import InputMediaPhoto, InputMediaVideo
from telegram.error import BadRequest, TelegramError

from .handlers import safe_reply  # resolved only when handler is running, after import
from .link_media import LinkMedia, MediaBatch, human_size, safe_link
from .own_media_retention_v62713 import track_mtproto

LOG = logging.getLogger("media_guard.large_download")
MiB = 1024 * 1024
BOT_SINGLE_UPLOAD_LIMIT = 45 * MiB  # safety margin under hosted Bot API 50 MB
BOT_PHOTO_LIMIT = 9 * MiB


def configured_limit(name: str, default: int, low: int, high: int) -> int:
    value = os.getenv(name, str(default)).strip()
    try:
        count = int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer from {low} to {high}.") from exc
    if not low <= count <= high:
        raise ValueError(f"{name} must be between {low} and {high}.")
    return count


class LargeLinkMedia(LinkMedia):
    """Use expanded quotas for /download only; /screen uses the old quotas."""
    @staticmethod
    def _setting(name, default, low, high):
        expanded = {
            'LINK_MAX_MB': ('DOWNLOAD_LARGE_MAX_MB', 768, 5, 1800),
            'LINK_MAX_MINUTES': ('DOWNLOAD_LARGE_MAX_MINUTES', 180, 1, 360),
            'LINK_MAX_TOTAL_MB': ('DOWNLOAD_LARGE_TOTAL_MB', 2048, 20, 4096),
            'LINK_MAX_ITEMS': ('DOWNLOAD_LARGE_MAX_ITEMS', 50, 1, 60),
            'PUBLIC_RANGE_CONNECTIONS': ('DOWNLOAD_RANGE_CONNECTIONS', 5, 2, 6),
            'PUBLIC_RANGE_MIN_MB': ('DOWNLOAD_RANGE_MIN_MB', 16, 8, 128),
        }
        if name in expanded:
            setting, desired, lower, upper = expanded[name]
            return configured_limit(setting, desired, lower, upper)
        return LinkMedia._setting(name, default, low, high)


def _name(item):
    return str(getattr(item, 'title', '') or 'Media').replace('\n', ' ').replace('\r', ' ')[:150]


def _valid_item(item):
    path = Path(item.file)
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError('Retrieved media file is unavailable.')
    actual = path.stat().st_size
    if not 0 < actual == int(item.size):
        raise ValueError('Retrieved file size did not match the downloaded bytes.')
    return path


def _photo(item):
    return (item.kind == 'photo' and Path(item.file).suffix.lower() in ('.jpg', '.jpeg', '.png')
            and item.size <= BOT_PHOTO_LIMIT)


def _bot_video(item):
    return item.kind == 'video' and Path(item.file).suffix.lower() == '.mp4' and item.size <= BOT_SINGLE_UPLOAD_LIMIT


def _can_album(item):
    return _photo(item) or _bot_video(item)


class TransferNotice:
    """One rate-limited status message for download, upload and partial results."""
    def __init__(self, message):
        from .link_media import ProgressNotice
        self.inner = ProgressNotice(message)
        self.message = message
        self.last_upload = 0.0
        self.last_current = -1
        self.skipped = []
        self.events = []
        self.guard = asyncio.Lock()

    async def __call__(self, event, force=False):
        if event.get('stage') == 'item_skipped':
            index = event.get('item_index', '?')
            reason = str(event.get('reason') or 'Unavailable')[:100]
            self.skipped.append(f'Item {index}: {reason}')
        await self.inner(event, force=force)

    async def sending(self, **kwargs):
        # MG40_MEDIA_RECOVERY: progress is coalesced, never awaited over network.
        from .media_runtime_v62840 import sending
        await sending(self, **kwargs)


class EphemeralMTProtoSender:
    """Single-use bot session; no access to the user's voice client/session."""
    def __init__(self):
        self.client = None
        self._peer_cache = set()  # MEDIAGUARD_PEER_CACHE_6265

    async def __aenter__(self):
        api_id = os.getenv('VOICE_API_ID') or os.getenv('TELEGRAM_API_ID', '')
        api_hash = os.getenv('VOICE_API_HASH') or os.getenv('TELEGRAM_API_HASH', '')
        token = os.getenv('BOT_TOKEN', '')
        if not (api_id and api_hash and token and str(api_id).isdigit()):
            raise RuntimeError('Large uploads require VOICE_API_ID, VOICE_API_HASH and BOT_TOKEN in .env.')
        try:
            # First import takes seconds on ARM; keep it off the event loop.
            await __import__('asyncio').to_thread(__import__('importlib').import_module, 'pyrogram')
            from pyrogram import Client
        except ImportError as exc:
            raise RuntimeError('PyrogramMod is not installed in the MediaGuard environment.') from exc
        from . import mtproto_session
        self.client = mtproto_session.make_bot_client('large_send', api_id, api_hash, token)
        # MG41_RUNTIME_SHIP: drain updates before storage.close.
        from .client_lifecycle_v62841 import attach as attach_lifecycle41
        attach_lifecycle41(self.client)
        try:
            await asyncio.wait_for(self.client.start(), timeout=50)
        except BaseException:
            mtproto_session.discard(self.client)
            try:
                await asyncio.wait_for(self.client.stop(), timeout=10)
            except Exception:
                pass
            self.client = None
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self.client is not None:
            try:
                from . import mtproto_session
                await mtproto_session.stop(self.client, 25)
            except Exception:
                LOG.warning('Temporary MTProto bot client did not close cleanly')
            finally:
                self.client = None

    async def send(self, *, chat_id, item, caption, notice, index, total, thread_id=None):
        """Upload a file once without recompression or video duration restrictions."""
        client = self.client
        if client is None:
            raise RuntimeError('Large-upload MTProto session has not started.')
        path = _valid_item(item)
        # Resolve group peer at most once per session, not for every album item.
        # Failed lookups are not cached; the actual send may still resolve peer.
        if chat_id not in self._peer_cache:
            try:
                await asyncio.wait_for(client.get_chat(chat_id), timeout=12)
                self._peer_cache.add(chat_id)
            except Exception as exc:
                LOG.debug('Large upload peer preflight: %s', type(exc).__name__)

        last = [0.0, 0, time.monotonic()]

        async def on_progress(current, total_bytes):
            now = time.monotonic()
            if now - last[0] < 2.5 and current < total_bytes:
                return
            elapsed = max(.001, now - last[2])
            speed = (current - last[1]) / elapsed if current >= last[1] else None
            eta = (total_bytes-current)/speed if speed and speed > 0 else None
            last[:] = [now, current, now]
            await notice.sending(kind='video' if item.kind == 'video' else 'file',
                                 item_index=index, total_items=total,
                                 bytes_done=current, bytes_total=total_bytes,
                                 speed=speed, eta=eta)

        args = {'chat_id': chat_id, 'caption': caption, 'progress': on_progress}
        if thread_id is not None:
            args['message_thread_id'] = thread_id
        # The video upload is preferred for MP4. Unsupported formats retain
        # their original bytes and are delivered as Telegram documents.
        if item.kind == 'video' and path.suffix.lower() == '.mp4':
            try:
                sent = await client.send_video(video=str(path), supports_streaming=True, **args)
                await track_mtproto(chat_id, sent, 'video')
                return
            except Exception as exc:
                detail = str(exc).upper()
                # A format-specific rejection may be safely retried as a file.
                # Never turn network, permission or flood errors into duplicates.
                if not any(marker in detail for marker in (
                    'VIDEO_CONTENT_TYPE_INVALID', 'VIDEO_FILE_INVALID', 'MEDIA_INVALID',
                    'VIDEO_INVALID', 'MEDIA_EMPTY', 'VIDEO_FORMAT_INVALID')):
                    raise
        sent = await client.send_document(document=str(path), file_name=path.name, **args)
        if item.kind in ('video', 'animation', 'photo', 'image', 'audio'):
            await track_mtproto(chat_id, sent, 'document')


async def _bot_single(bot, chat_id, item, caption, options, *, thread_id=None):
    path = _valid_item(item)
    args = {'chat_id': chat_id, 'caption': caption, **options}
    if thread_id is not None:
        args['message_thread_id'] = thread_id
    with path.open('rb') as stream:
        if _photo(item):
            await bot.send_photo(photo=stream, **args)
        elif item.kind == 'video' and path.suffix.lower() == '.mp4':
            await bot.send_video(video=stream, supports_streaming=True, **args)
        elif item.kind == 'animation':
            await bot.send_animation(animation=stream, **args)
        else:
            await bot.send_document(document=stream, filename=path.name, **args)


async def _bot_album(bot, chat_id, items, caption, options, *, thread_id=None):
    args = {'chat_id': chat_id, **options}
    if thread_id is not None:
        args['message_thread_id'] = thread_id
    with ExitStack() as stack:
        media = []
        for ix, item in enumerate(items):
            stream = stack.enter_context(_valid_item(item).open('rb'))
            if _photo(item):
                media.append(InputMediaPhoto(stream, caption=caption if ix == 0 else None))
            else:
                media.append(InputMediaVideo(stream, caption=caption if ix == 0 else None,
                                             supports_streaming=True))
        await bot.send_media_group(media=media, **args)


async def deliver_items(handler, url, chat_id, notice, folder, *, thread_id=None):
    started_at = time.monotonic()
    source = LargeLinkMedia(handler.s, mode='download')
    # Bound temporary disk usage independently of Telegram's upload ceiling.
    # Keep 128 MiB free for the running bot and filesystem operations.
    available = shutil.disk_usage(folder).free - 128 * MiB
    if available < 32 * MiB:
        raise RuntimeError('Insufficient storage for a safe media download.')
    source.max_bytes = min(source.max_bytes, available)
    source.max_total_bytes = min(source.max_total_bytes, available)
    try:
        from .media_runtime_v62840 import retrieve as retrieve40, reconcile as reconcile40
        original = await retrieve40(source, url, folder, notice)
        from .download_reconcile_v6256 import reconcile_download
        original = await reconcile40(source, original, url, folder, notice)
    finally:
        await source.close()
    retrieval_seconds = round(time.monotonic() - started_at, 3)
    items = original.items if isinstance(original, MediaBatch) else [original]
    if not items:
        raise ValueError('Source did not return any downloadable media.')
    maximum = configured_limit('DOWNLOAD_MTProto_MAX_MB', 1800, 50, 1900) * MiB
    published = 0
    photos = videos = album_groups = 0
    failures = list(notice.skipped)
    if isinstance(original, MediaBatch) and original.truncated and not failures:
        failures.append('Some source items could not be retrieved.')
    options = {'read_timeout': 180, 'write_timeout': 240, 'pool_timeout': 120}
    bot = handler.s.bot
    from .media_runtime_v62840 import send_once
    index = 0
    async with AsyncExitStack() as sessions:
        mtproto = None
        while index < len(items):
            item = items[index]
            if _can_album(item):
                batch = []
                while index + len(batch) < len(items) and len(batch) < 10:
                    candidate = items[index + len(batch)]
                    if not _can_album(candidate):
                        break
                    batch.append(candidate)
                if len(batch) >= 2:
                    try:
                        await notice.sending(kind='album', item_index=index+1,
                                             total_items=len(items), force=True)
                        await send_once(_bot_album(bot, chat_id, batch,
                                         f'Download · Gallery ({len(items)} items)', options,
                                         thread_id=thread_id))
                        for media in batch:
                            if media.kind == 'photo':photos += 1
                            if media.kind == 'video':videos += 1
                            media.file.unlink(missing_ok=True)
                        published += len(batch)
                        album_groups += 1
                        index += len(batch)
                        continue
                    except BadRequest as exc:
                        # Retry individually only when Telegram definitely
                        # rejected the album's media format. Network/timeouts
                        # may have accepted the album; retry could duplicate it.
                        reason = str(exc).lower()
                        if not any(word in reason for word in (
                            'media invalid', 'media_group', 'wrong type',
                            'video content type', 'grouped media invalid',
                            'media empty', 'failed to process')):
                            raise
                        LOG.warning('Telegram rejected album media; retrying individually')
            index += 1
            if item.size > maximum:
                failures.append(f'Item {index}: exceeds configured MTProto upload limit')
                continue
            try:
                await notice.sending(kind=item.kind, item_index=index, total_items=len(items), force=True)
                caption = f'Download · {_name(item)}\nSize: {human_size(item.size)}'
                if item.size <= BOT_SINGLE_UPLOAD_LIMIT:
                    await send_once(_bot_single(bot, chat_id, item, caption, options, thread_id=thread_id))
                else:
                    if os.getenv('DOWNLOAD_MTProto_ENABLED', '1') != '1':
                        raise RuntimeError('MTProto large uploads are disabled in configuration.')
                    if mtproto is None:
                        # MG_UPLOAD_GATE_6271: serialize large MTProto sessions and retry only pre-send chunk failures.
                        from .mtproto_send_recovery_v6271 import ResilientMTProtoSender
                        mtproto = await sessions.enter_async_context(ResilientMTProtoSender(EphemeralMTProtoSender))
                    await send_once(mtproto.send(chat_id=chat_id, item=item, caption=caption, notice=notice,
                                       index=index, total=len(items), thread_id=thread_id))
                published += 1
                photos += int(item.kind == 'photo')
                videos += int(item.kind == 'video')
                item.file.unlink(missing_ok=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Don't leak signed original URLs or credentials into a chat.
                LOG.warning('Media delivery failed for item %s: %s', index, type(exc).__name__)
                failures.append(f'Item {index}: delivery failed ({type(exc).__name__})')
    skipped = bool(failures) or (isinstance(original, MediaBatch) and original.truncated)
    LOG.info('download_timing source_s=%.3f total_s=%.3f items=%d sent=%d',
             retrieval_seconds, time.monotonic()-started_at, len(items), published)
    return {
        'sent': published, 'total': len(items), 'photos': photos, 'videos': videos,
        'albums': album_groups, 'partial': skipped,
        'failed': failures[:12],
    }


async def handle_download(handler, update, context):
    """Narrow replacement for /download; all original auth/rate checks kept."""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type not in ('group', 'supergroup') or msg.sender_chat:
        raise ValueError('Use /download in the configured group using a personal account.')
    if chat.id != handler.s.voice.cfg.chat_id:
        raise ValueError('Public downloads are restricted to the configured voice group.')
    await handler.s.require_admin(user.id, chat.id)
    if len(context.args) != 1:
        raise ValueError('Use /download followed by one public HTTPS media link.')
    url = safe_link(context.args[0])
    if not handler.s.gate.allow(('link_download', user.id), 1, 60):
        raise ValueError('Please wait one minute before downloading another file.')
    if not handler.s.gate.allow(('link_download_group', chat.id), 3, 60):
        raise ValueError('Group download limit reached (three requests per minute).')
    status = await safe_reply(msg, 'download · checking the link...')
    notice = TransferNotice(status)
    thread_id = getattr(msg, 'message_thread_id', None)

    async def task():
        try:
            handler.s.config.data_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='large_download_', dir=str(handler.s.config.data_dir)) as tmp:
                from .media_runtime_v62840 import bounded_delivery
                result = await bounded_delivery(handler, url, chat.id, notice, Path(tmp), deliver_items, thread_id=thread_id)
            lines = [f'Download · {"Partial" if result["partial"] else "Completed"}',
                     f'Files sent: {result["sent"]}/{result["total"]}',
                     f'Photos: {result["photos"]} · Videos: {result["videos"]}',
                     f'Telegram albums: {result["albums"]}']
            if result['failed']:
                lines.append('Unavailable items: ' + str(len(result['failed'])))
                lines.extend(result['failed'][:3])
            elif result['partial']:
                lines.append('Some source items were unavailable or exceeded limits.')
            try:
                await status.edit_text('\n'.join(lines))
            except TelegramError:
                pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            ref = await handler.s.errors.record('link_download', exc, chat.id)
            LOG.warning('Large download failed: %s', type(exc).__name__)
            try:
                await status.edit_text(f'download · unavailable\nreference: {ref}')
            except TelegramError:
                pass

    context.application.create_task(task(), name=f'large_download_{chat.id}_{msg.message_id}')
