"""Low-overhead Telegram photo delivery with safe, actionable diagnostics.

No disk writes, no browser launches, no failure messages in group chats.
No automatic retry after network/ambiguous outcomes (avoids duplicates).
"""
from __future__ import annotations

import asyncio
from hashlib import sha256
import html
import re
from io import BytesIO
import logging

LOG = logging.getLogger('media_guard.xp.delivery')

_IMAGE_ERRORS = ('image_process_failed', 'photo_invalid_dimensions', 'photo_ext_invalid',
                 'photo_invalid', 'image process failed', 'photo dimensions are invalid',
                 'photo invalid dimensions', 'wrong type of the web page content',
                 'file must be non-empty', 'wrong file identifier')
_CAPTION_ERRORS = ('can\'t parse entities', 'cannot parse entities', 'entity bounds',
                   'entities too long', 'caption is too long')
_PERMISSIONS = ('not enough rights', 'chat write forbidden', 'bot was blocked',
                'forbidden: bot', 'chat not found', 'group is deactivated',
                'have no rights', 'need administrator rights')


def classify_error(exc):
    s = str(exc).lower()
    if any(x in s for x in _PERMISSIONS):
        return 'permission_or_chat'
    if any(x in s for x in _CAPTION_ERRORS):
        return 'caption_entities'
    if any(x in s for x in _IMAGE_ERRORS):
        return 'photo_format_or_dimensions'
    if 'reply message not found' in s or 'message to be replied not found' in s:
        return 'reply_reference'
    if 'too many requests' in s or 'retry after' in s:
        return 'telegram_rate_limit'
    if 'request entity too large' in s or 'file is too big' in s:
        return 'photo_too_large'
    # Stable fingerprint correlates unknown failures without logging sensitive raw data.
    return type(exc).__name__ + '_' + sha256(str(exc).encode('utf8', 'replace')).hexdigest()[:8]


def _named_image(data, filename):
    if not isinstance(data, bytes) or len(data) < 100:
        raise ValueError('empty_or_invalid_photo_payload')
    obj = BytesIO(data)
    obj.name = filename
    return obj


def _fix_image_sync(data: bytes) -> bytes:
    """Produce Telegram-friendly RGB JPEG only if original was refused deterministically."""
    from PIL import Image, ImageOps
    with Image.open(BytesIO(data)) as original:
        original.load()
        if original.width * original.height > 20_000_000:
            raise ValueError('image exceeds local safety ceiling')
        if min(original.size) <= 0:
            raise ValueError('invalid photo dimensions')
        pic = ImageOps.exif_transpose(original).convert('RGB')
        # JPEG sendPhoto limit and aspect ratio; constrain only the fallback.
        if max(pic.size) > 2560:
            pic.thumbnail((2560, 2560), Image.Resampling.LANCZOS)
        if max(pic.size) / max(1, min(pic.size)) > 16:
            raise ValueError('unsupported photo aspect ratio')
        stream = BytesIO()
        pic.save(stream, format='JPEG', quality=87, optimize=True)
        return stream.getvalue()


async def deliver_photo(*, message=None, bot=None, chat_id=None, data: bytes, filename='photo.jpg',
                        caption=None, parse_mode=None, logger=None, label='photo', brand_dir=None):
    """Send exactly one image; retry at most once for deterministic BadRequest.

    Returns the message or None.  No retries for network timeouts (send may have
    succeeded), FloodWait or permissions.  Designed to be awaited from PTB handlers.
    """
    from telegram.error import BadRequest, TelegramError

    log = logger or LOG
    if message is None and (bot is None or chat_id is None):
        raise ValueError('missing_target')
    kwargs = {'read_timeout': 25, 'write_timeout': 25, 'connect_timeout': 12, 'pool_timeout': 12}
    if caption is not None:
        kwargs['caption'] = caption
    if parse_mode is not None:
        kwargs['parse_mode'] = parse_mode

    async def send(payload, name, options):
        image = _named_image(payload, name)
        try:
            if message is not None:
                return await message.reply_photo(photo=image, do_quote=False, **options)
            return await bot.send_photo(chat_id=chat_id, photo=image, **options)
        finally:
            image.close()

    # The /dcover signature is intentionally philosophy-only (v6.19.0).
    # The parameter is retained for compatibility with older callers.
    del brand_dir

    try:
        return await send(data, filename, kwargs)
    except BadRequest as exc:
        category = classify_error(exc)
        log.warning('XP PHOTO | %s | rejected=%s', label, category)
        if category not in ('caption_entities', 'photo_format_or_dimensions', 'reply_reference', 'photo_too_large'):
            return None
        # A deterministic rejection means the first request was not delivered.
        # Do not resend after NetworkError/TimedOut, as delivery is ambiguous.
        retry = dict(kwargs)
        new_data, new_name = data, filename
        if category == 'caption_entities':
            retry.pop('parse_mode', None)
            if caption is not None:
                # Plain fallback still retains a real @username mention.
                retry['caption'] = html.unescape(re.sub(r'<[^>]*>', '', caption))[:1024]
        elif category in ('photo_format_or_dimensions', 'photo_too_large'):
            try:
                new_data = await asyncio.to_thread(_fix_image_sync, data)
                new_name = 'photo_fallback.jpg'
            except (OSError, ValueError) as err:
                log.warning('XP PHOTO | %s | fallback_encode=%s', label, type(err).__name__)
                return None
        elif category == 'reply_reference':
            # Reply style fails on some deleted commands; use chat_id directly.
            if message is None or bot is None or chat_id is None:
                return None
            retry.pop('do_quote', None)
            image = _named_image(data, filename)
            try:
                return await bot.send_photo(chat_id=chat_id, photo=image, **retry)
            except TelegramError as again:
                log.warning('XP PHOTO | %s | fallback_rejected=%s', label, classify_error(again))
                return None
            finally:
                image.close()
        try:
            return await send(new_data, new_name, retry)
        except TelegramError as again:
            log.warning('XP PHOTO | %s | fallback_rejected=%s', label, classify_error(again))
            return None
    except TelegramError as exc:
        log.warning('XP PHOTO | %s | not_delivered=%s', label, classify_error(exc))
        return None
