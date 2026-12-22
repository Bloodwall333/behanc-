"""BEHANC 6.28.81: live bot-scoped avatar retrieval for visual cards.

The one photo source for every card. Only current Bot API reads; never reuse a
file_id across bot tokens.

Order: memory, disk (any age, a day-old copy is refreshed in the background), Telegram.
A caller waits at most CARD_WAIT; the download itself goes on and the next card has it.
"No photo" is remembered only when Telegram said so, a failed read never counts as that.
"""
from __future__ import annotations
import asyncio
from collections import OrderedDict
import hashlib
import io
import logging
import os
from pathlib import Path
import re
import time
from telegram.error import BadRequest, NetworkError, TimedOut
from .loop_metrics import metrics as _metrics

LOG = logging.getLogger('media_guard.avatar81')
MAX_SIZE = 2_000_000
MAX_PIXELS = 12_000_000
CACHE_LIMIT = 256
CACHE_BYTES = 12_000_000
DISK_TTL = 86400
CARD_WAIT = 15.0
FETCH_LIMIT = 90.0
NET = dict(read_timeout=20, connect_timeout=15, pool_timeout=15)
DISK = Path(os.getenv('DATA_DIR') or Path(__file__).resolve().parent.parent / 'data').expanduser() / 'cache' / 'avatars'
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


async def _patient(call):
    """One more try after a transport fault; these are all plain reads."""
    try:
        return await call()
    except (TimedOut, NetworkError) as exc:
        if isinstance(exc, BadRequest):
            raise
        await asyncio.sleep(1)
        return await call()


async def _download(bot, fid):
    f = await _patient(lambda: bot.get_file(fid, **NET))
    size = getattr(f, 'file_size', None)
    if size is not None and not 0 < int(size) <= MAX_SIZE:
        return None
    raw = bytes(await _patient(lambda: f.download_as_bytearray(**NET)))
    return raw if await asyncio.to_thread(_valid, raw) else None


def _pick(sizes):
    # Cards draw avatars up to 240 px: take the smallest size >=320 px so they stay sharp.
    sizes = [s for s in sizes if getattr(s, 'file_id', None)]
    if not sizes:
        return None
    big = [s for s in sizes if min(getattr(s, 'width', 0), getattr(s, 'height', 0)) >= 320]
    if big:
        return min(big, key=lambda s: s.width * s.height)
    return max(sizes, key=lambda s: getattr(s, 'width', 0) * getattr(s, 'height', 0))


def _disk_path(group, uid, unique=''):
    # Only digits and the Telegram unique id (base64url) reach the filename.
    unique = ''.join(ch for ch in str(unique) if ch.isalnum() or ch in '-_')[:64]
    return DISK / f"{'g' if group else 'u'}{abs(int(uid))}_{unique}.img"


def _disk_files(group, uid):
    return list(DISK.glob(_disk_path(group, uid).name.replace('_.img', '_*.img')))


def _disk_read(group, uid, unique=None):
    """(bytes or None, fresh). unique=None: any stored photo of this id; else that exact version."""
    try:
        paths = _disk_files(group, uid) if unique is None else [_disk_path(group, uid, unique)]
        for p in paths:
            if not p.is_file():
                continue
            raw = p.read_bytes()
            if _valid(raw):
                fresh = time.time() - p.stat().st_mtime < DISK_TTL
                if unique is not None:
                    os.utime(p)          # Telegram just confirmed this version
                return raw, fresh
    except OSError:
        pass
    return None, False


def _disk_forget(group, uid):
    try:
        for p in _disk_files(group, uid):
            p.unlink(missing_ok=True)
    except OSError:
        pass


def _disk_write(group, uid, unique, raw):
    try:
        DISK.mkdir(parents=True, exist_ok=True)
        _disk_forget(group, uid)
        tmp = _disk_path(group, uid, unique).with_suffix('.tmp')
        tmp.write_bytes(raw)
        tmp.replace(tmp.with_suffix('.img'))
    except OSError as exc:
        LOG.debug('AVATAR81 disk cache write failed: %s', type(exc).__name__)


async def _fetch(bot, uid, group):
    """Returns (bytes or None, confirmed) where confirmed means Telegram said there is no photo."""
    candidates, confirmed = [], False
    if not group:
        try:
            result = await _patient(lambda: bot.get_user_profile_photos(uid, limit=1, **NET))
            rows = getattr(result, 'photos', ()) or ()
            best = _pick(rows[0]) if rows else None
            if best is not None:
                candidates.append((best.file_id, getattr(best, 'file_unique_id', '') or ''))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _throttle_exception(exc):
                raise
            LOG.debug('AVATAR81 history not available: %s', type(exc).__name__)
    if not candidates:
        # getChat is the fallback for users and the primary for groups; small = 160 px.
        try:
            chat = await _patient(lambda: bot.get_chat(uid, **NET))
            photo = getattr(chat, 'photo', None)
            for kind in ('big', 'small'):
                fid = getattr(photo, kind + '_file_id', None)
                if fid:
                    candidates.append((fid, getattr(photo, kind + '_file_unique_id', '') or ''))
            confirmed = not candidates
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _throttle_exception(exc):
                raise
            LOG.debug('AVATAR81 chat photo unavailable: %s', type(exc).__name__)
    for fid, unique in candidates:
        if unique:
            raw, _ = await asyncio.to_thread(_disk_read, group, uid, unique)
            if raw:
                return raw, False
        try:
            raw = await _download(bot, fid)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _throttle_exception(exc):
                raise
            LOG.debug('AVATAR81 file unavailable: %s', type(exc).__name__)
            continue
        if raw:
            if unique:
                await asyncio.to_thread(_disk_write, group, uid, unique, raw)
            return raw, False
    return None, confirmed


async def _load(bot, uid, group, key, identity):
    raw, fresh = await asyncio.to_thread(_disk_read, group, uid)
    if raw and fresh:
        return _remember(key, raw, DISK_TTL)
    if raw:
        # Yesterday's face now, today's for the next card.
        _remember(key, raw, 1800)
        _spawn(('refresh', *key), _online(bot, uid, group, key, identity, stale=raw))
        return raw
    return await _online(bot, uid, group, key, identity)


def _remember(key, raw, ttl):
    _CACHE[key] = (time.monotonic() + ttl, raw)
    _CACHE.move_to_end(key)
    _prune()
    return raw


async def _online(bot, uid, group, key, identity, stale=None):
    loop = asyncio.get_running_loop()
    global _GATE, _GATE_LOOP
    if _GATE is None or _GATE_LOOP is not loop:
        _GATE = asyncio.Semaphore(6)
        _GATE_LOOP = loop
    result, confirmed = None, False
    async with _GATE:
        if time.monotonic() >= _COOLDOWNS.get(identity, 0):
            try:
                result, confirmed = await asyncio.wait_for(_fetch(bot, uid, group), FETCH_LIMIT)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                delay = _throttle_exception(exc)
                if delay:
                    _COOLDOWNS[identity] = max(_COOLDOWNS.get(identity, 0), time.monotonic() + delay)
                    LOG.info('AVATAR81 Bot API RetryAfter honored; avatar requests paused')
                else:
                    LOG.debug('AVATAR81 read failed: %s', type(exc).__name__)
    if result:
        return _remember(key, result, DISK_TTL)
    if confirmed:
        # Removed or hidden by its owner: do not keep showing the old copy.
        await asyncio.to_thread(_disk_forget, group, uid)
        return _remember(key, None, 1800)
    return _remember(key, stale, 1800 if stale else 5)


def _spawn(key, coro):
    task = _PENDING.get(key)
    if task is not None:
        coro.close()
        return task
    task = asyncio.create_task(coro, name='behanc-avatar81')
    _PENDING[key] = task
    task.add_done_callback(lambda t, k=key: _complete(k, t))
    return task


def _complete(key, task):
    if _PENDING.get(key) is task:
        _PENDING.pop(key, None)
    if not task.cancelled():
        try:
            task.exception()
        except Exception:
            pass


async def photo_bytes(bot, uid, *, is_group=False, wait=CARD_WAIT):
    async with _metrics.timed('avatar'):
        return await _photo_bytes(bot, uid, is_group, wait)


async def _photo_bytes(bot, uid, is_group, wait):
    try:
        uid = int(uid)
    except (TypeError, ValueError, OverflowError):
        return None
    if (is_group and uid >= 0) or (not is_group and uid <= 0):
        return None
    identity = _identity(bot)
    key = (*identity, bool(is_group), uid)
    entry = _CACHE.get(key)
    if entry and entry[0] > time.monotonic():
        _CACHE.move_to_end(key)
        return entry[1]
    if key not in _PENDING and len(_PENDING) >= 256:
        return None
    task = _spawn(key, _load(bot, uid, bool(is_group), key, identity))
    # wait() never cancels the download: whoever asks next finds it done.
    await asyncio.wait({task}, timeout=wait)
    return task.result() if task.done() and not task.cancelled() and task.exception() is None else None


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


async def user_photo_from_service(service, user_id):
    # photo_bytes keeps hits 24 h (memory + disk); misses are short so a blip never hides a photo.
    return await _user_photo_uncached(service, user_id)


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


_NAMES = OrderedDict()  # (chat_id, user_id) -> (expires_at, name, username)
_PLACEHOLDER = re.compile(r'(?i)(?:user|member)[\s_#-]*\d*')


def placeholder(name):
    text = str(name or '').strip()
    return not text or bool(_PLACEHOLDER.fullmatch(text))


async def real_name(bot, chat_id, uid, name=None, username=None):
    """(name, username) for cards: DB name, else live Telegram name, never "user<id>"."""
    if not placeholder(name):
        return str(name).strip(), username
    key = (int(chat_id or 0), int(uid))
    hit = _NAMES.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1], hit[2]
    live, answered = None, False
    for call in ((lambda: bot.get_chat_member(chat_id, uid)) if chat_id else None, lambda: bot.get_chat(uid)):
        if call is None:
            continue
        try:
            obj = await asyncio.wait_for(call(), 8)
            obj = getattr(obj, 'user', None) or obj
            if int(obj.id) == int(uid):
                live = (str(getattr(obj, 'full_name', '') or '').strip(), getattr(obj, 'username', None))
                break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            answered = answered or isinstance(exc, BadRequest)
            continue
    if live is None:
        # A slow network is not a deleted account.
        return ('@' + username if username else 'deleted account' if answered else 'member'), username
    full, handle = live
    handle = handle or username
    if placeholder(full):
        full = '@' + handle if handle else (full or 'deleted account')
    _NAMES[key] = (time.monotonic() + DISK_TTL, full, handle)
    _NAMES.move_to_end(key)
    while len(_NAMES) > 512:
        _NAMES.popitem(last=False)
    return full, handle
