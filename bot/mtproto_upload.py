"""Isolated MTProto bot-side media retrieval for larger private uploads.

A fresh PyrogramMod session authenticates as the same bot, not as the user's
voice companion. This avoids competing for the voice user's session.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil


def upload_limit_bytes() -> int:
    """At least 600 MiB even with stale legacy SCREEN_UPLOAD_MAX_MB=100.

    Reject bad configurations. The larger limit is restricted to authenticated
    MTProto DM retrieval; the public Bot API path remains <= 19 MiB.
    """
    import logging
    raw = os.getenv('SCREEN_UPLOAD_MAX_MB', '600')
    try:
        configured = int(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError('SCREEN_UPLOAD_MAX_MB must be an integer (600 or 650).') from exc
    if not 1 <= configured <= 650:
        raise ValueError('SCREEN_UPLOAD_MAX_MB must be between 1 and 650; values below 600 are upgraded.')
    if configured < 600:
        logging.getLogger('media_guard.screen.upload').warning(
            'Legacy SCREEN_UPLOAD_MAX_MB=%d elevated to 600 MiB by v48', configured)
    return max(600, configured) * 1024 * 1024


async def download_private_mp4(*, api_id: int, api_hash: str, bot_token: str,
                               user_id: int, message_id: int, expected_unique_id: str,
                               destination: Path, max_bytes: int, progress_callback=None) -> Path:
    """Retrieve a specific, authorized DM message through MTProto.

    Bot API polling still handles commands, authorization and UI. The separate
    Pyrogram bot client fetches the exact message by ID in the same private chat.
    """
    if not (api_id > 0 and api_hash and bot_token):
        raise RuntimeError('VOICE_API_ID / VOICE_API_HASH and BOT_TOKEN are required for MTProto uploads.')
    if user_id <= 0 or message_id <= 0 or not expected_unique_id:
        raise ValueError('Invalid private upload identifiers.')
    destination = Path(destination)
    if destination.exists() or destination.name != 'uploaded.mp4':
        raise ValueError('Invalid temporary upload destination.')

    try:
        # First import takes seconds on ARM; keep it off the event loop.
        await __import__('asyncio').to_thread(__import__('importlib').import_module, 'pyrogram')
        from pyrogram import Client
    except ImportError as exc:
        raise RuntimeError('PyrogramMod must be installed in the bot Python environment.') from exc

    from . import mtproto_session
    client = mtproto_session.make_bot_client('upload', api_id, api_hash, bot_token)
    # MG41_RUNTIME_SHIP: drain updates before storage.close.
    from .client_lifecycle_v62841 import attach as attach_lifecycle41
    attach_lifecycle41(client)
    try:
        try:
            async with asyncio.timeout(300):
                await client.start()
        except BaseException:
            mtproto_session.discard(client)
            raise
        async with asyncio.timeout(40):
            msg = await client.get_messages(user_id, message_id)
        if not msg or getattr(getattr(msg, 'from_user', None), 'id', None) != user_id:
            raise PermissionError('The requested private message does not belong to the member.')
        media = getattr(msg, 'video', None) or getattr(msg, 'document', None)
        if media is None or getattr(media, 'file_unique_id', None) != expected_unique_id:
            raise PermissionError('The MTProto media does not match the authorized upload.')
        size = getattr(media, 'file_size', None)
        if not isinstance(size, int) or not 0 < size <= max_bytes:
            raise ValueError('Uploaded file exceeds the configured size limit.')
        if shutil.disk_usage(destination.parent).free < size + 128 * 1024 * 1024:
            raise ValueError('Insufficient disk space for the private MP4 upload.')
        # downloads write to the requested absolute path; downloaded bytes will
        # be validated again (size, real container and video stream) by caller.
        async with asyncio.timeout(3600):
            kw = {'progress': progress_callback} if progress_callback else {}
            result = await client.download_media(msg, file_name=str(destination), **kw)
        if not result or Path(result).resolve() != destination.resolve():
            raise RuntimeError('MTProto did not return the expected temporary MP4 path.')
        actual = destination.stat().st_size
        if not 0 < actual <= max_bytes or actual != size:
            raise ValueError('MTProto download was truncated or exceeded the limit.')
        return destination
    finally:
        try:
            await mtproto_session.stop(client, 20)
        except Exception:
            pass
