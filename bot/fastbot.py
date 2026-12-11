"""Behanc Bot API client: one place for transport settings and hot-path caching.

Why this exists
---------------
A single group command used to pass through several independent guards, and
each one asked Telegram ``getChatMember`` for the same (chat, user) pair. On a
tablet that is 3-4 sequential round trips (often 1 s or more) before the real
command even starts.

``BehancBot`` answers repeated ``getChatMember`` calls from a short-lived
cache and merges concurrent identical requests into one network call. Any
call that changes membership or rights drops the affected entries first, and
``chat_member`` / ``my_chat_member`` updates drop them as they arrive, so a
promote/demote/ban is never read back stale.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
import os
import time

from telegram.ext import ExtBot
from telegram.request import HTTPXRequest

LOG = logging.getLogger('behanc.fastbot')


def _env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return min(high, max(low, value))


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        return default
    return min(high, max(low, value))


MEMBER_TTL = _env_float('BEHANC_MEMBER_CACHE_SECONDS', 15.0, 0.0, 120.0)
MEMBER_MAX = 4096

# Module level on purpose: PTB freezes Bot instances after __init__.
_cache: "OrderedDict[tuple[str, int], tuple[float, object]]" = OrderedDict()
_inflight: dict[tuple[str, int], asyncio.Task] = {}
_stats = {'hit': 0, 'miss': 0, 'merged': 0}
_epoch = [0]  # bumped by every eviction; a lookup started before it is not cached


def _key(chat_id, user_id):
    return (str(chat_id), int(user_id))


def forget(chat_id=None, user_id=None) -> None:
    """Drop cached members: one pair, one whole chat, or everything."""
    _epoch[0] += 1
    if chat_id is None:
        _cache.clear()
        return
    chat = str(chat_id)
    if user_id is not None:
        _cache.pop((chat, int(user_id)), None)
        _inflight.pop((chat, int(user_id)), None)
        return
    for key in [k for k in _cache if k[0] == chat]:
        _cache.pop(key, None)


def stats() -> dict:
    return dict(_stats, size=len(_cache), ttl=MEMBER_TTL)


def _settle(key, task: asyncio.Task, epoch: int) -> None:
    """Runs once per network lookup, even if every caller was cancelled."""
    if _inflight.get(key) is task:
        _inflight.pop(key, None)
    if task.cancelled() or task.exception() is not None:
        return  # failures are never cached; exception counted as retrieved
    if epoch != _epoch[0]:
        return  # membership changed while this answer was in flight
    _cache[key] = (time.monotonic(), task.result())
    _cache.move_to_end(key)
    while len(_cache) > MEMBER_MAX:
        _cache.popitem(last=False)


class BehancBot(ExtBot):
    async def get_chat_member(self, chat_id, user_id, *args, **kwargs):
        if MEMBER_TTL <= 0:
            return await super().get_chat_member(chat_id, user_id, *args, **kwargs)
        key = _key(chat_id, user_id)
        hit = _cache.get(key)
        now = time.monotonic()
        if hit is not None and now - hit[0] < MEMBER_TTL:
            _cache.move_to_end(key)
            _stats['hit'] += 1
            return hit[1]
        task = _inflight.get(key)
        if task is not None:
            _stats['merged'] += 1
            return await asyncio.shield(task)
        _stats['miss'] += 1
        task = asyncio.ensure_future(
            ExtBot.get_chat_member(self, chat_id, user_id, *args, **kwargs))
        _inflight[key] = task
        task.add_done_callback(lambda done, k=key, e=_epoch[0]: _settle(k, done, e))
        return await asyncio.shield(task)

    # Profile photos and file paths change rarely; every card used to fetch
    # them again for each member on each render.
    async def get_user_profile_photos(self, user_id, *args, **kwargs):
        key = ('photos', int(user_id), repr(args), repr(sorted((k, v) for k, v in kwargs.items()
                                                                if k in ('offset', 'limit'))))
        return await _cached(key, PHOTOS_TTL,
                             lambda: ExtBot.get_user_profile_photos(self, user_id, *args, **kwargs))

    async def get_file(self, file_id, *args, **kwargs):
        key = ('file', str(getattr(file_id, 'file_id', file_id)))
        return await _cached(key, FILE_TTL, lambda: ExtBot.get_file(self, file_id, *args, **kwargs))

    # Every call below changes what getChatMember would return.
    async def promote_chat_member(self, chat_id, user_id, *args, **kwargs):
        forget(chat_id, user_id)
        try:
            return await super().promote_chat_member(chat_id, user_id, *args, **kwargs)
        finally:
            forget(chat_id, user_id)

    async def restrict_chat_member(self, chat_id, user_id, *args, **kwargs):
        forget(chat_id, user_id)
        try:
            return await super().restrict_chat_member(chat_id, user_id, *args, **kwargs)
        finally:
            forget(chat_id, user_id)

    async def ban_chat_member(self, chat_id, user_id, *args, **kwargs):
        forget(chat_id, user_id)
        try:
            return await super().ban_chat_member(chat_id, user_id, *args, **kwargs)
        finally:
            forget(chat_id, user_id)

    async def unban_chat_member(self, chat_id, user_id, *args, **kwargs):
        forget(chat_id, user_id)
        try:
            return await super().unban_chat_member(chat_id, user_id, *args, **kwargs)
        finally:
            forget(chat_id, user_id)

    async def set_chat_administrator_custom_title(self, chat_id, user_id, *args, **kwargs):
        forget(chat_id, user_id)
        try:
            return await super().set_chat_administrator_custom_title(chat_id, user_id, *args, **kwargs)
        finally:
            forget(chat_id, user_id)

    async def set_chat_permissions(self, chat_id, *args, **kwargs):
        forget(chat_id)
        try:
            return await super().set_chat_permissions(chat_id, *args, **kwargs)
        finally:
            forget(chat_id)

    async def leave_chat(self, chat_id, *args, **kwargs):
        forget(chat_id)
        return await super().leave_chat(chat_id, *args, **kwargs)


# --------------------------------------------------------------------------
# Generic short-lived cache with in-flight merging (profile photos, getFile).
# --------------------------------------------------------------------------
PHOTOS_TTL = _env_float('BEHANC_PHOTO_CACHE_SECONDS', 600.0, 0.0, 3600.0)
FILE_TTL = 1800.0  # Telegram keeps a file_path valid for at least one hour
_generic: "OrderedDict[tuple, tuple[float, object]]" = OrderedDict()
_generic_inflight: dict[tuple, asyncio.Task] = {}


async def _cached(key, ttl, fetch):
    if ttl <= 0:
        return await fetch()
    hit = _generic.get(key)
    if hit is not None and time.monotonic() - hit[0] < ttl:
        _generic.move_to_end(key)
        return hit[1]
    task = _generic_inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(fetch())
        _generic_inflight[key] = task

        def done(t, k=key):
            if _generic_inflight.get(k) is t:
                _generic_inflight.pop(k, None)
            if not t.cancelled() and t.exception() is None:
                _generic[k] = (time.monotonic(), t.result())
                _generic.move_to_end(k)
                while len(_generic) > 2048:
                    _generic.popitem(last=False)
        task.add_done_callback(done)
    return await asyncio.shield(task)


# Downloaded bytes, keyed by Telegram's permanent file_unique_id.
_bytes: "OrderedDict[str, bytes]" = OrderedDict()
_bytes_total = [0]
BYTES_LIMIT = 24 * 1024 * 1024
ITEM_LIMIT = 2 * 1024 * 1024


def install_file_cache() -> None:
    """File.download_as_bytearray answers repeated avatars from memory."""
    from telegram import File
    if getattr(File, '_behanc_cached', False):
        return
    original = File.download_as_bytearray

    async def download_as_bytearray(self, buf=None, *args, **kwargs):
        key = getattr(self, 'file_unique_id', None)
        if buf is None and key and key in _bytes:
            _bytes.move_to_end(key)
            return bytearray(_bytes[key])
        data = await original(self, buf, *args, **kwargs)
        if buf is None and key and len(data) <= ITEM_LIMIT:
            blob = bytes(data)
            old = _bytes.pop(key, None)
            if old is not None:
                _bytes_total[0] -= len(old)
            _bytes[key] = blob
            _bytes_total[0] += len(blob)
            while _bytes_total[0] > BYTES_LIMIT and _bytes:
                _, gone = _bytes.popitem(last=False)
                _bytes_total[0] -= len(gone)
        return data

    File.download_as_bytearray = download_as_bytearray
    File._behanc_cached = True


def build_bot(token: str, rate_limiter=None) -> BehancBot:
    """Same transport limits the old ApplicationBuilder chain used."""
    request = HTTPXRequest(
        connection_pool_size=_env_int('MG_CONNECTION_POOL', 32, 32, 96),
        connect_timeout=15.0,
        read_timeout=float(_env_int('MG82_READ_TIMEOUT', 45, 30, 90)),
        write_timeout=float(_env_int('MG82_WRITE_TIMEOUT', 60, 30, 120)),
        media_write_timeout=float(_env_int('MG82_MEDIA_WRITE_TIMEOUT', 90, 30, 180)),
        pool_timeout=float(_env_int('MG82_POOL_TIMEOUT', 20, 15, 45)),
    )
    updates = HTTPXRequest(connection_pool_size=2, connect_timeout=15.0, read_timeout=40.0)
    return StyledBehancBot(token, request=request, get_updates_request=updates, rate_limiter=rate_limiter)


def install_invalidation(app) -> None:
    """chat_member / my_chat_member updates evict the pair before anyone reads it."""
    from telegram import Update
    from telegram.ext import TypeHandler

    async def evict(update, _context):
        change = update.chat_member or update.my_chat_member
        if change is not None:
            forget(change.chat.id, change.new_chat_member.user.id)

    app.add_handler(TypeHandler(Update, evict, block=True), group=-3_000_000)


# --------------------------------------------------------------------------
# House text style on every outgoing text and caption (see text_style.py).
# --------------------------------------------------------------------------
from .text_style import style as _style  # noqa: E402


from .text_style import decorate as _decorate  # noqa: E402


def _plain(kwargs, entities_key):
    """Only messages without explicit entities may be converted to HTML."""
    return not kwargs.get(entities_key)


def _caption(kwargs):
    if isinstance(kwargs.get('caption'), str):
        if _plain(kwargs, 'caption_entities') and kwargs.get('parse_mode') is None:
            kwargs['caption'], mode = _decorate(kwargs['caption'], None, 'caption')
            if mode:
                kwargs['parse_mode'] = mode
        else:
            kwargs['caption'] = _style(kwargs['caption'], kwargs.get('parse_mode'))
    return kwargs


def _text(text, kwargs):
    if _plain(kwargs, 'entities') and kwargs.get('parse_mode') is None and isinstance(text, str):
        text, mode = _decorate(text, None, 'text')
        if mode:
            kwargs['parse_mode'] = mode
        return text
    return _style(text, kwargs.get('parse_mode'))


class _Styled:
    async def send_message(self, chat_id, text, *args, **kwargs):
        if args:  # positional parse_mode etc.: leave untouched
            return await super().send_message(chat_id, _style(text, None), *args, **kwargs)
        return await super().send_message(chat_id, _text(text, kwargs), **kwargs)

    async def edit_message_text(self, text, *args, **kwargs):
        if args:
            return await super().edit_message_text(_style(text, None), *args, **kwargs)
        return await super().edit_message_text(_text(text, kwargs), **kwargs)

    async def edit_message_caption(self, *args, **kwargs):
        return await super().edit_message_caption(*args, **_caption(kwargs))

    async def send_photo(self, *args, **kwargs):
        return await super().send_photo(*args, **_caption(kwargs))

    async def send_video(self, *args, **kwargs):
        return await super().send_video(*args, **_caption(kwargs))

    async def send_document(self, *args, **kwargs):
        return await super().send_document(*args, **_caption(kwargs))

    async def send_animation(self, *args, **kwargs):
        return await super().send_animation(*args, **_caption(kwargs))

    async def send_audio(self, *args, **kwargs):
        return await super().send_audio(*args, **_caption(kwargs))

    async def send_voice(self, *args, **kwargs):
        return await super().send_voice(*args, **_caption(kwargs))


class StyledBehancBot(_Styled, BehancBot):
    """BehancBot + house text style. This is the class the bot runs with."""
