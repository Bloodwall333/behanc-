"""Register Media Guard's outgoing media in the existing /delc queue.

Bots normally do not receive updates for their own sent messages. Tracking
successful send_* results closes that gap without changing existing moderator,
SQLite, /delc timing, /types or /antidelete rules.
"""
from __future__ import annotations

import functools
import inspect
import logging
import time

from .behanc_media_retention_v62950.runtime import media_type

LOG = logging.getLogger('media_guard.own_media_retention')

_SERVICE = None

METHOD_TYPES = {
    'send_photo': 'photo',
    'send_video': 'video',
    'send_animation': 'animation',
    'send_sticker': 'sticker',
    'send_video_note': 'video_note',
    'send_voice': 'voice',
    'send_audio': 'audio',
    'send_document': 'document',
    'send_media_group': None,
}


def kind_of(message, suggested=None):
    """Determine the media type from the Telegram response, not from filenames."""
    # A successful album returns a separate Message for every element.
    for kind in ('animation', 'sticker', 'photo', 'video', 'video_note', 'voice', 'audio', 'document'):
        if getattr(message, kind, None):
            return kind
    return suggested


def _in_group(message):
    chat = getattr(message, 'chat', None)
    return getattr(chat, 'type', None) in ('group', 'supergroup')


async def _retention(service, chat_id):
    """The /delc manager once /delc was used in this chat, else None (old panel settings apply)."""
    manager = getattr(service, 'media_retention51', None)
    if manager is None or not manager.runtime.allowed(chat_id):
        return None
    await manager.start()
    return manager if await manager.store.call('config', chat_id) else None


async def track_mtproto(chat_id, message, kind):
    """Large files leave through the MTProto client, which the Bot API wrappers never see."""
    try:
        manager = await _retention(_SERVICE, chat_id) if _SERVICE is not None else None
        if manager is not None and message is not None:
            await manager.enqueue(int(chat_id), int(message.id), kind, time.time())
    except Exception as exc:
        LOG.warning('Failed to queue own upload | chat=%s | reason=%s', chat_id, type(exc).__name__)


async def record_outgoing(service, result, *, hinted_type=None):
    """Record media only after the Bot API has confirmed delivery.

    SQLite's INSERT OR IGNORE makes this safe against duplicate callbacks.
    Failure to track must not turn a successfully sent message into a false
    sending error, which could cause the caller to publish it twice.
    """
    if result is None:
        return 0
    messages = result if isinstance(result, (list, tuple)) else (result,)
    recorded = 0
    settings_by_chat = {}
    exemption_by_chat = {}
    retention_by_chat = {}
    for message in messages:
        if not _in_group(message):
            continue
        chat_id = getattr(message.chat, 'id', None)
        message_id = getattr(message, 'message_id', None)
        if not isinstance(chat_id, int) or not isinstance(message_id, int) or message_id <= 0:
            continue
        kind = kind_of(message, suggested=hinted_type)
        if kind not in METHOD_TYPES.values():
            continue
        if kind is None:
            continue
        try:
            if chat_id not in retention_by_chat:
                retention_by_chat[chat_id] = await _retention(service, chat_id)
            retention = retention_by_chat[chat_id]
            if retention is not None:
                # /delc writes its settings to the retention queue, so that queue decides.
                if kind != 'document' or media_type(message):
                    date = getattr(message, 'date', None)
                    stamp = date.timestamp() if date is not None else time.time()
                    recorded += bool(await retention.enqueue(chat_id, message_id, kind, stamp))
                continue
            if chat_id not in settings_by_chat:
                settings_by_chat[chat_id] = await service.db.group(chat_id)
            cfg = settings_by_chat[chat_id]
            if not cfg or not cfg['active'] or not cfg['enabled'] or kind not in cfg['media']:
                continue
            if chat_id not in exemption_by_chat:
                bot_id = getattr(service.bot, 'id', None)
                exemption_by_chat[chat_id] = await service.db.is_exempt(chat_id, bot_id)
            if exemption_by_chat[chat_id]:
                continue
            date = getattr(message, 'date', None)
            created_at = date.timestamp() if date is not None else time.time()
            # Standard /delc supports at most 47 hours, safely below Bot API's
            # deletion cutoff of 48 hours.
            if time.time() - created_at >= 48 * 3600:
                LOG.info('Own-media item already past Telegram deletion limit | chat=%s', chat_id)
                continue
            bot_id = getattr(service.bot, 'id', None)
            await service.db.enqueue(
                chat_id, message_id, kind,
                created_at, created_at + cfg['delay_seconds'],
                getattr(message, 'message_thread_id', None),
                sender_user_id=bot_id,
            )
            recorded += 1
        except Exception as exc:
            # Log and continue processing remaining album entries. No exception
            # may propagate into the original send success path.
            LOG.warning('Failed to queue own media | chat=%s | id=%s | reason=%s',
                        chat_id, message_id, type(exc).__name__)
    if recorded:
        LOG.debug('Own media queued for /delc | messages=%d', recorded)
    return recorded


def install(service):
    """Instrument the bot instance's PTB send methods once per process.

    PTB's ExtBot uses slots in some versions, so patch the class methods rather
    than adding writable attributes to an ExtBot instance. Bound wrappers act
    only for this exact bot object, never for other instances.
    """
    global _SERVICE
    _SERVICE = service
    cls = type(service.bot)
    installed = 0
    for method_name, kind in METHOD_TYPES.items():
        original = getattr(cls, method_name, None)
        if original is None or not inspect.iscoroutinefunction(original):
            LOG.warning('PTB method not available; skipped %s', method_name)
            continue
        if getattr(original, '__mg_self_media_62713__', False):
            continue

        def create_wrapper(original_method, suggested_type, name):
            @functools.wraps(original_method)
            async def wrapped(bot, *args, **kwargs):
                response = await original_method(bot, *args, **kwargs)
                if bot is service.bot:
                    try:
                        await record_outgoing(service, response, hinted_type=suggested_type)
                    except Exception as exc:
                        LOG.warning('Own-media tracking failed after %s | %s', name, type(exc).__name__)
                return response
            wrapped.__mg_self_media_62713__ = True
            return wrapped

        setattr(cls, method_name, create_wrapper(original, kind, method_name))
        installed += 1
    pin = getattr(cls, 'pin_chat_message', None)
    if inspect.iscoroutinefunction(pin) and not getattr(pin, '__mg_self_media_62713__', False):
        @functools.wraps(pin)
        async def pin_and_keep(bot, chat_id, message_id, *args, **kwargs):
            done = await pin(bot, chat_id, message_id, *args, **kwargs)
            manager = getattr(service, 'media_retention51', None)
            if bot is service.bot and manager is not None:
                try:
                    await manager.start()
                    await manager.store.call('pin', int(chat_id), int(message_id))
                except Exception as exc:
                    LOG.warning('Pinned media stays queued | reason=%s', type(exc).__name__)
            return done
        pin_and_keep.__mg_self_media_62713__ = True
        cls.pin_chat_message = pin_and_keep
    # MG_QUIZ_MEDIA_GUARD_v62759 | protect ONLY images linked to active quiz polls
    from .quiz_poll_media_guard_v62759 import install as install_quiz_photo_guard
    install_quiz_photo_guard(service)
    LOG.info('Own-media /delc tracking installed | methods=%d', installed)
    return installed
