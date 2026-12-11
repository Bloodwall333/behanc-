"""Stable, owner-controlled GLOBAL photo branding and user avatar commands.

/flogo is intentionally independent of deleted command replies: status and
errors use Telegram send_message directly. No arbitrary URL fetch outside the
existing Web public-network security policy. Existing per-chat logos remain
available as fallback until a global logo is configured.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageOps
from telegram.ext import CommandHandler

from .link_media import safe_link
from .xp.w_cover import W_COVER_ADMIN_ID

LOG = logging.getLogger('media_guard.profile_brand')
MAX_DOWNLOAD = 3_000_000
MAX_SAVED = 1_500_000


def _owner_id():
    """Optional operator override, with a safe default shared with /wcover."""
    raw = os.getenv('DCOVER_ADMIN_ID', '').strip()
    try:
        candidate = int(raw) if raw else int(W_COVER_ADMIN_ID)
    except (ValueError, TypeError):
        LOG.error('Invalid DCOVER_ADMIN_ID configuration; owner default retained')
        return int(W_COVER_ADMIN_ID)
    if candidate <= 0:
        LOG.error('Invalid DCOVER_ADMIN_ID configuration; owner default retained')
        return int(W_COVER_ADMIN_ID)
    return candidate


def brand_path(base, chat_id):
    """One logo shared across groups, only rendered on philosophy cards."""
    return Path(base) / 'branding' / 'bot_logo.png'


def _legacy_brand_path(base, chat_id):
    return Path(base) / 'branding' / (str(int(chat_id)) + '.png')


def _read_image(path):
    try:
        if path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= MAX_SAVED:
            return path.read_bytes()
    except (OSError, ValueError):
        LOG.warning('Configured brand image cannot be read')
    return None


def load_brand(base, chat_id):
    data = _read_image(brand_path(base, chat_id))
    return data if data is not None else _read_image(_legacy_brand_path(base, chat_id))


def overlay_brand(canvas, data, center, diameter=64):
    try:
        with Image.open(io.BytesIO(data)) as original:
            icon = ImageOps.exif_transpose(original).convert('RGBA')
            icon.thumbnail((diameter, diameter), Image.Resampling.LANCZOS)
            x = int(center[0] - icon.width / 2)
            y = int(center[1] - icon.height / 2)
            if canvas.mode == 'RGBA':
                canvas.alpha_composite(icon, (x, y))
            else:
                canvas.paste(icon, (x, y), icon)
    except (OSError, ValueError):
        LOG.warning('Unable to render the configured logo')


def _encode(body):
    with Image.open(io.BytesIO(body)) as original:
        if original.format not in ('PNG', 'JPEG', 'WEBP'):
            raise ValueError('only PNG, JPEG and WEBP images are supported')
        if not (64 <= original.width <= 5000 and 64 <= original.height <= 5000):
            raise ValueError('image dimensions outside supported limits')
        if original.width * original.height > 12_000_000:
            raise ValueError('image exceeds pixel limit')
        image = ImageOps.exif_transpose(original).convert('RGBA')
        image.thumbnail((512, 512), Image.Resampling.LANCZOS)
        encoded = io.BytesIO()
        image.save(encoded, format='PNG', optimize=True)
        if encoded.tell() > MAX_SAVED:
            raise ValueError('processed image exceeds size limit')
        return encoded.getvalue()


def _atomic(path, body):
    if path.is_symlink() or path.parent.is_symlink():
        raise OSError('unsafe logo destination')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.brand-', suffix='.png')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


async def _send(context, message, text):
    """Never quote a command that may have already been auto-deleted."""
    if message is None:
        return None
    params = {'chat_id': message.chat_id, 'text': text}
    thread_id = getattr(message, 'message_thread_id', None)
    if thread_id is not None:
        params['message_thread_id'] = thread_id
    try:
        return await context.bot.send_message(**params)
    except Exception as exc:
        LOG.warning('Command status direct delivery failed: %s', type(exc).__name__)
        try:
            return await message.reply_text(text, do_quote=False)
        except Exception as fallback_exc:
            LOG.error('Command status delivery failed: %s', type(fallback_exc).__name__)
            return None


async def _finish(context, message, pending, text):
    if pending is not None:
        try:
            return await context.bot.edit_message_text(
                chat_id=message.chat_id, message_id=pending.message_id, text=text)
        except Exception as exc:
            LOG.warning('Could not edit command status: %s', type(exc).__name__)
    return await _send(context, message, text)


class BrandCommands:
    def __init__(self, service):
        self.s = service

    async def dcover(self, update, context):
        message = update.effective_message
        user = update.effective_user
        if message is None:
            LOG.warning('/flogo update has no message')
            return
        if user is None:
            await _send(context, message, 'Logo · Unable to identify the sender.')
            return
        if user.id != _owner_id():
            await _send(context, message, 'Logo · Only the configured owner can change the bot logo.')
            return
        args = list(context.args or [])
        if len(args) > 1:
            await _send(context, message, 'Logo · Uso: /flogo URL | status | off')
            return
        arg = args[0] if args else 'status'
        global_path = brand_path(self.s.config.data_dir, message.chat_id)
        if arg.casefold() in ('status', 'show'):
            global_logo = _read_image(global_path)
            fallback = _read_image(_legacy_brand_path(self.s.config.data_dir, message.chat_id))
            state = 'Quote signature configured for all chats.' if global_logo else (
                'Older chat-specific logo is active here.' if fallback else 'No bot logo configured.')
            await _send(context, message, 'Logo · ' + state)
            return
        if arg.casefold() in ('off', 'remove', 'clear'):
            try:
                if global_path.is_symlink():
                    raise OSError('unsafe logo path')
                await asyncio.to_thread(global_path.unlink, missing_ok=True)
                legacy_path = _legacy_brand_path(self.s.config.data_dir, message.chat_id)
                if not legacy_path.is_symlink():
                    await asyncio.to_thread(legacy_path.unlink, missing_ok=True)
                await _send(context, message, 'Logo · Global logo removed.')
            except OSError:
                LOG.warning('Failed to remove global logo')
                await _send(context, message, 'Logo · Could not remove the image. Check file permissions.')
            return
        try:
            url = safe_link(arg)
            if (urlsplit(url).hostname or '').lower() == 'ibb.co':
                raise ValueError('use a direct i.ibb.co link, not an ibb.co page')
        except (ValueError, TypeError):
            await _send(context, message, 'Logo · Use a direct public HTTPS PNG, JPG or WEBP image URL. An ibb.co page is not an image URL.')
            return

        pending = await _send(context, message, 'Logo · Checking the image…')
        try:
            async with asyncio.timeout(40):
                # One validated HTTPS download; avoids verify_cover() downloading twice.
                raw, _, status = await self.s.web.bytes(url, limit=MAX_DOWNLOAD)
                if status != 200 or not 100 <= len(raw) <= MAX_DOWNLOAD:
                    raise ValueError('invalid image transfer')
                png = await asyncio.to_thread(_encode, raw)
                await asyncio.to_thread(_atomic, global_path, png)
        except ValueError:
            LOG.warning('dcover invalid image or unsupported format')
            await _finish(context, message, pending,
                          'Logo · Invalid image. Send a direct HTTPS PNG, JPG or WEBP URL.')
        except (TimeoutError, OSError):
            LOG.warning('dcover download timeout or filesystem error')
            await _finish(context, message, pending,
                          'Logo · The image could not be saved. Check the URL, connection and disk permissions.')
        except Exception as exc:
            LOG.warning('dcover error: %s', type(exc).__name__)
            await _finish(context, message, pending,
                          'Logo · Could not download the image. Check the direct link and try again.')
        else:
            LOG.info('Global branding image saved successfully')
            await _finish(context, message, pending,
                          'Logo · Saved. Used only in philosophy cards (/f), without a background badge.')

    async def v(self, update, context):
        message = update.effective_message
        chat = update.effective_chat
        user = update.effective_user
        if not message or not chat or not user:
            return
        args = context.args or []
        reply = getattr(message, 'reply_to_message', None)
        if reply and reply.from_user:
            uid = reply.from_user.id
        elif not args or args[0].casefold() in ('me', 'myself'):
            uid = user.id
        else:
            needle = ' '.join(args).strip()
            if not needle or len(needle) > 72 or any(c in needle for c in '\r\n\x00'):
                await _send(context, message, 'Use /v me, reply /v, /v @username, or /v exact name.')
                return
            db = self.s.xp.db.db
            if needle.startswith('@'):
                name = needle[1:]
                if not name or len(name) > 32 or not name.replace('_', '').isalnum():
                    await _send(context, message, 'Invalid username.')
                    return
                sql = 'SELECT user_id FROM xp_users WHERE chat_id=? AND username=? COLLATE NOCASE LIMIT 2'
            else:
                name = needle
                sql = ('SELECT user_id FROM xp_users WHERE chat_id=? AND '
                       '(username=? COLLATE NOCASE OR name=? COLLATE NOCASE) LIMIT 2')
            params = (chat.id, name) if needle.startswith('@') else (chat.id, name, name)
            try:
                async with db.execute(sql, params) as cursor:
                    rows = await cursor.fetchall()
            except Exception as exc:
                LOG.warning('Profile lookup failed: %s', type(exc).__name__)
                await _send(context, message, 'Unable to search recorded group members right now.')
                return
            if not rows:
                await _send(context, message, 'User not found among recorded group members.')
                return
            if len(rows) != 1:
                await _send(context, message, 'Name is ambiguous. Reply to the user or provide @username.')
                return
            uid = int(rows[0][0])
        try:
            async with asyncio.timeout(12):
                data = await self.s.xp.avatar(uid)
            if not data:
                await _send(context, message, 'No accessible profile photo for this user.')
                return
            photo = io.BytesIO(data)
            photo.name = 'profile.jpg'
            params = {'chat_id': chat.id, 'photo': photo, 'caption': 'Profile photo'}
            topic = getattr(message, 'message_thread_id', None)
            if topic is not None:
                params['message_thread_id'] = topic
            await context.bot.send_photo(**params)
        except Exception as exc:
            LOG.warning('Profile photo retrieval: %s', type(exc).__name__)
            await _send(context, message, 'Unable to retrieve the profile photo right now.')


def install(app, service):
    instance = BrandCommands(service)
    app.add_handler(CommandHandler('v', instance.v), group=-1)
    # /dcover belongs to the /d ranking header (ultraviolet). Both used to run on
    # the same message and answer twice; the philosophy logo now lives on /flogo.
    app.add_handler(CommandHandler('flogo', instance.dcover), group=-1)
    LOG.info('Commands registered: /v and /flogo (group=-1, global branding)')
    return instance
