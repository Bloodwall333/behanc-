"""Warm Pyrogram's in-memory access-hash cache for the configured group call.

Uses only the companion user session; no Bot API or persistent group databases
are changed. Designed for PyrogramMod with in-memory session strings.
"""
from __future__ import annotations

import asyncio
import logging
import os

LOG = logging.getLogger('media_guard.voice.peer')


def _bounded_env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except (ValueError, TypeError):
        value = default
    return min(maximum, max(minimum, value))


async def warm_voice_target(client, chat_id: int) -> None:
    """Resolve peer/access_hash in the *same* Client PyTgCalls later uses.

    A different diagnostic Client being able to see the group does not fill
    this Client's isolated, in-memory cache. On a miss, enumerate dialogs once,
    bounded by count and wall-clock time, then resolve the peer again.
    """
    chat_id = int(chat_id)
    try:
        peer = await client.resolve_peer(chat_id)
        if peer is not None:
            LOG.info('VOICE PEER | cached | chat_id=%s', chat_id)
            return
    except Exception as exc:
        LOG.info('VOICE PEER | uncached; scanning dialogs | reason=%s', type(exc).__name__)

    limit = _bounded_env_int('VOICE_PEER_SCAN_LIMIT', 600, 50, 2000)
    timeout = _bounded_env_int('VOICE_PEER_SCAN_TIMEOUT', 45, 10, 65)

    async def locate() -> bool:
        async for dialog in client.get_dialogs(limit=limit):
            chat = getattr(dialog, 'chat', None)
            if getattr(chat, 'id', None) == chat_id:
                return True
        return False

    try:
        found = await asyncio.wait_for(locate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            'VOICE_PEER_DISCOVERY_TIMEOUT: Telegram dialogs did not load within '
            f'{timeout}s; verify network connectivity.'
        ) from exc
    except Exception as exc:
        raise RuntimeError(
            'VOICE_PEER_DISCOVERY_FAILED: Telegram dialogs unavailable ('
            + type(exc).__name__ + ').'
        ) from exc

    if not found:
        raise RuntimeError(
            'VOICE_PEER_NOT_FOUND: MTProto user cannot find the voice group '
            f'{chat_id} within {limit} dialogs. Confirm account membership and group ID.'
        )
    try:
        peer = await client.resolve_peer(chat_id)
        if peer is None:
            raise RuntimeError('resolve_peer returned no peer')
    except Exception as exc:
        raise RuntimeError(
            'VOICE_PEER_UNRESOLVED: group appears in dialogs but could not be '
            'resolved in the voice session (' + type(exc).__name__ + ').'
        ) from exc
    LOG.info('VOICE PEER | resolved in worker session | chat_id=%s', chat_id)
