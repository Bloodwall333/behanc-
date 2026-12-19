"""BEHANC 6.28.81: live bot-scoped avatar retrieval for visual cards.

Only current Bot API reads. Never reuse Telegram file_id across bot tokens.
No file download or logging of secrets; no changes to XP or SQLite.
"""
from __future__ import annotations
import asyncio
from collections import OrderedDict
import hashlib
import io
import logging
from pathlib import Path
import time
from .loop_metrics import metrics as _metrics

LOG = logging.getLogger('media_guard.avatar81')
MAX_SIZE = 2_000_000
MAX_PIXELS = 12_000_000
CACHE_LIMIT = 144
CACHE_BYTES = 12_000_000
_CACHE = OrderedDict()
_PENDING = {}
_GATE = None
_GATE_LOOP = None
_COOLDOWNS = {}


def _valid(raw):
    if not isinstance(raw, (bytes, bytearray)) or not 0 < len(raw) <= MAX_SIZE:
        return False
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as im:
            if im.format not in ('JPEG', 'PNG', 'WEBP') or im.width * im.height > MAX_PIXELS:
                return False
            im.verify()
        return True
    except Exception:
        return False


def _identity(bot):
    # The token never appears in logs, caches, or diagnostics.
    token = str(getattr(bot, 'token', '') or '')
    return hashlib.sha256(token.encode()).hexdigest()[:20], id(bot)


def _throttle_exception(exc):
    # A real Bot API RetryAfter is respected, never bypassed or retried.
    if exc.__class__.__name__ == 'RetryAfter':
        value = getattr(exc, 'retry_after', 30)
        try:
            if hasattr(value, 'total_seconds'):
                value = value.total_seconds()
            return max(1.0, min(float(value), 21600.0))
        except (TypeError, ValueError):
            return 30.0
    return 0.0


def _prune():
    now = time.monotonic()
    for key, entry in tuple(_CACHE.items()):
        if entry[0] < now:
            _CACHE.pop(key, None)
    used = sum(len(item[1] or b'') for item in _CACHE.values())
    while _CACHE and (len(_CACHE) > CACHE_LIMIT or used > CACHE_BYTES):
        _, item = _CACHE.popitem(last=False)
        used -= len(item[1] or b'')
    for key, deadline in tuple(_COOLDOWNS.items()):
        if deadline < now:
            _COOLDOWNS.pop(key, None)


async def _download(bot, fid):
    f = await bot.get_file(fid, read_timeout=5, connect_timeout=3, pool_timeout=3)
    size = getattr(f, 'file_size', None)
    if size is not None and not 0 < int(size) <= MAX_SIZE:
        return None
    raw = bytes(await f.download_as_bytearray(read_timeout=7, connect_timeout=3, pool_timeout=3))
    return raw if await asyncio.to_thread(_valid, raw) else None


async def _fetch(bot, uid, group):
    ids = []
    try:
        async with asyncio.timeout(14):
            if not group:
                try:
                    result = await asyncio.wait_for(bot.get_user_profile_photos(
                        uid, limit=1, read_timeout=3, connect_timeout=3, pool_timeout=3), timeout=4)
                    rows = getattr(result, 'photos', ()) or ()
                    if rows:
                        sizes = sorted(rows[0], key=lambda x: getattr(x, 'width', 0) * getattr(x, 'height', 0), reverse=True)
                        ids.extend(getattr(s, 'file_id', None) for s in sizes[:3])
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if _throttle_exception(exc):
                        raise
                    LOG.debug('AVATAR81 history not available: %s', type(exc).__name__)
            for fid in dict.fromkeys(x for x in ids if x):
                try:
                    data = await _download(bot, fid)
                    if data:
                        return data
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if _throttle_exception(exc):
                        raise
                    LOG.debug('AVATAR81 history file unavailable: %s', type(exc).__name__)
            # getChat is an independent fallback (and primary for groups).
            try:
                chat = await asyncio.wait_for(bot.get_chat(
                    uid, read_timeout=3, connect_timeout=3, pool_timeout=3), timeout=4)
                photo = getattr(chat, 'photo', None)
                candidate_ids = [getattr(photo, 'big_file_id', None), getattr(photo, 'small_file_id', None)]
                for fid in dict.fromkeys(x for x in candidate_ids if x and x not in ids):
                    try:
                        data = await _download(bot, fid)
                        if data:
                            return data
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if _throttle_exception(exc):
                            raise
                        LOG.debug('AVATAR81 chat file unavailable: %s', type(exc).__name__)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _throttle_exception(exc):
                    raise
                LOG.debug('AVATAR81 chat photo unavailable: %s', type(exc).__name__)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if _throttle_exception(exc):
            raise
        LOG.debug('AVATAR81 photo timeout or failure: %s', type(exc).__name__)
    return None


async def _load(bot, uid, group, key, identity):
    loop = asyncio.get_running_loop()
    global _GATE, _GATE_LOOP
    if _GATE is None or _GATE_LOOP is not loop:
        _GATE = asyncio.Semaphore(3)
        _GATE_LOOP = loop
    result = None
    if time.monotonic() >= _COOLDOWNS.get(identity, 0):
        async with _GATE:
            if time.monotonic() >= _COOLDOWNS.get(identity, 0):
                try:
                    result = await _fetch(bot, uid, group)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    delay = _throttle_exception(exc)
                    if delay:
                        _COOLDOWNS[identity] = max(_COOLDOWNS.get(identity, 0), time.monotonic() + delay)
                        LOG.warning('AVATAR81 Bot API RetryAfter honored; avatar requests paused')
                    else:
                        LOG.debug('AVATAR81 read failed: %s', type(exc).__name__)
    _CACHE[key] = (time.monotonic() + (180 if result else 8), result)
    _CACHE.move_to_end(key)
    _prune()
    return result


def _complete(key, task):
    if _PENDING.get(key) is task:
        _PENDING.pop(key, None)
    if not task.cancelled():
        try:
            task.exception()
        except Exception:
            pass


async def photo_bytes(bot, uid, *, is_group=False):
    async with _metrics.timed('avatar'):
        return await _photo_bytes(bot, uid, is_group=is_group)


async def _photo_bytes(bot, uid, *, is_group=False):
    try:
        uid = int(uid)
    except (TypeError, ValueError, OverflowError):
        return None
    if (is_group and uid >= 0) or (not is_group and uid <= 0):
        return None
    identity = _identity(bot)
    key = (*identity, bool(is_group), uid)
    entry = _CACHE.get(key)
    now = time.monotonic()
    if entry and entry[0] > now:
        _CACHE.move_to_end(key)
        return entry[1]
    if _COOLDOWNS.get(identity, 0) > now:
        return None
    task = _PENDING.get(key)
    if task is None:
        if len(_PENDING) >= 22:
            return None
        task = asyncio.create_task(_load(bot, uid, bool(is_group), key, identity), name='behanc-avatar81')
        _PENDING[key] = task
        task.add_done_callback(lambda t, k=key: _complete(k, t))
    return await asyncio.shield(task)


def _local(service, uid):
    try:
        uid = int(uid)
        data_root = Path(service.config.data_dir)
        folder = data_root / 'xp' / 'avatar_overrides'
        path = folder / f'{uid}.jpg'
        if uid > 0 and all(not p.is_symlink() for p in (data_root, folder.parent, folder, path)):
            if path.is_file() and 0 < path.stat().st_size <= MAX_SIZE:
                raw = path.read_bytes()
                return raw if _valid(raw) else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return None


_PHOTOS = {}  # user_id -> (expires_at, bytes or None)


async def user_photo_from_service(service, user_id):
    # Avatar downloads cost ~2 s each on the tablet: keep them 30 min (misses 10 min).
    import time
    hit = _PHOTOS.get(user_id)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    raw = await _user_photo_uncached(service, user_id)
    if len(_PHOTOS) >= 256:
        _PHOTOS.pop(next(iter(_PHOTOS)))
    _PHOTOS[user_id] = (time.monotonic() + (1800 if raw else 600), raw)
    return raw


async def _user_photo_uncached(service, user_id):
    override = await asyncio.to_thread(_local, service, user_id)
    if override:
        return override
    raw = await photo_bytes(service.bot, user_id)
    if raw:
        return raw
    # Never substitute an old bot's file_id. The existing aesthetic fallback
    # is local only; if it is missing, renderers use their own initials.
    try:
        p = Path(service.config.data_dir) / 'xp' / 'avatar_fallback.jpg'
        if p.is_file() and not p.is_symlink() and 0 < p.stat().st_size <= MAX_SIZE:
            raw = await asyncio.to_thread(p.read_bytes)
            return raw if _valid(raw) else None
    except (OSError, TypeError, AttributeError):
        pass
    return None
