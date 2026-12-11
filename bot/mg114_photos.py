"""BEHANC 6.28.14 — bounded Telegram profile/group photography.

Only fetches images visible to the *current* bot. No MTProto, token sharing,
third-party scraping or persistence. The cache is tied to the live Bot object.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
import os
import time

LOG = logging.getLogger('media_guard.mg114.photos')
_CACHE: OrderedDict[tuple[int, bool, int], tuple[float, bytes | None]] = OrderedDict()
_PENDING: dict[tuple[int, bool, int], asyncio.Task] = {}
_GATE = asyncio.Semaphore(4)
_MAX = 160
_MAX_SIZE = 2_000_000


def _ttl(name, default, lo, hi):
    try:
        return max(lo, min(hi, float(os.environ.get(name, default))))
    except (TypeError, ValueError, OverflowError):
        return default


def _valid(raw):
    """Exclude empty, oversized, and non-image (e.g. JSON error payloads)."""
    return bool(raw) and len(raw) <= _MAX_SIZE and (
        raw.startswith(b'\xff\xd8\xff') or
        raw.startswith(b'\x89PNG\r\n\x1a\n') or
        (raw.startswith(b'RIFF') and raw[8:12] == b'WEBP')
    )


def _timeout_kwargs():
    return {'read_timeout': 5.5, 'connect_timeout': 3.0, 'pool_timeout': 3.0}


async def _retry_read(fn, *, retries=1):
    """Retry only idempotent read operations after transient transport faults."""
    for attempt in range(retries+1):
        try:
            return await fn()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            transient = type(exc).__name__ in {'TimedOut','NetworkError','RetryAfter','TimeoutError'}
            if not transient or attempt == retries:
                raise
            await asyncio.sleep(.14 * (attempt+1))


async def _fetch(bot, entity_id, is_group):
    async def metadata():
        if is_group:
            chat = await bot.get_chat(entity_id, **_timeout_kwargs())
            photo = getattr(chat, 'photo', None)
            return getattr(photo, 'big_file_id', None) or getattr(photo, 'small_file_id', None)
        photos = await bot.get_user_profile_photos(entity_id, limit=1, **_timeout_kwargs())
        rows = getattr(photos, 'photos', ()) or ()
        return rows[0][-1].file_id if rows and rows[0] else None

    file_id = None
    try:
        file_id = await _retry_read(metadata)
    except Exception as exc:
        LOG.debug('MG114 PHOTO | metadata failed | kind=%s type=%s', 'group' if is_group else 'user', type(exc).__name__)
    if not file_id and not is_group:
        # Some user photographs are visible via getChat but not via photo history.
        try:
            chat = await _retry_read(lambda: bot.get_chat(entity_id, **_timeout_kwargs()), retries=0)
            photo = getattr(chat, 'photo', None)
            file_id = getattr(photo, 'big_file_id', None) or getattr(photo, 'small_file_id', None)
        except Exception:
            pass
    if not file_id:
        return None
    async def download(fid):
        obj = await _retry_read(lambda: bot.get_file(fid, **_timeout_kwargs()))
        size = getattr(obj, 'file_size', None)
        if size is not None and (size < 1 or size > _MAX_SIZE):
            return None
        raw = await _retry_read(lambda: obj.download_as_bytearray(**_timeout_kwargs()))
        result = bytes(raw)
        return result if _valid(result) else None
    try:
        return await download(file_id)
    except Exception as exc:
        # Do not reuse cached Telegram file IDs after switching BOT_TOKEN.
        # Re-ask metadata exactly once only when the identifier itself is rejected.
        reason = str(exc).lower()
        if ('wrong file identifier' in reason or 'file_id' in reason or 'file identifier' in reason):
            try:
                fresh = await metadata()
                if fresh and fresh != file_id:
                    return await download(fresh)
            except Exception:
                pass
        LOG.debug('MG114 PHOTO | download failed | kind=%s type=%s', 'group' if is_group else 'user', type(exc).__name__)
        return None


async def _load_cache(bot, entity_id, is_group, key):
    async with _GATE:
        try:
            result = await asyncio.wait_for(_fetch(bot, entity_id, is_group), timeout=16.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.debug('MG114 PHOTO | lookup failed | kind=%s type=%s',
                      'group' if is_group else 'user', type(exc).__name__)
            result = None
    lifetime = (_ttl('MG114_PHOTO_GROUP_TTL', 55, 10, 300) if is_group
                else _ttl('MG114_PHOTO_USER_TTL', 110, 15, 600)) if result else _ttl('MG114_PHOTO_MISS_TTL', 9, 3, 30)
    _CACHE[key] = (time.monotonic()+lifetime, result)
    _CACHE.move_to_end(key)
    while len(_CACHE) > _MAX:
        _CACHE.popitem(last=False)
    if result:
        LOG.debug('MG114 PHOTO | retrieved | kind=%s bytes=%d',
                  'group' if is_group else 'user',len(result))
    return result


def _observed_task(key, task):
    if _PENDING.get(key) is task:
        _PENDING.pop(key, None)
    if not task.cancelled():
        try:task.exception()
        except Exception:pass


async def photo_bytes(bot, entity_id: int, *, is_group: bool = False) -> bytes | None:
    # MG42_INTEGRITY: use the same per-bot bounded photo loader.
    from .native_avatar_v62881 import photo_bytes as current_bot_photo
    return await current_bot_photo(bot, entity_id, is_group=is_group)
