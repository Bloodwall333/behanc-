"""BEHANC 6.29.47.3: isolate /play requests and retire stale playlist jobs.

One synchronous handler per /play; no additional long-lived poller/task.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import logging

LOG = logging.getLogger('behanc.play_epoch473')
_REQUEST_EPOCH = ContextVar('behanc_play_epoch_629473', default=None)


def require_fresh(music, snapshot=None):
    """Check before AND after blocking lookups/locks to reject superseded jobs."""
    own = _REQUEST_EPOCH.get() if snapshot is None else snapshot
    latest = getattr(music, '_play_guard_epoch', 0)
    if own is not None and own != latest:
        from .music_media import MusicError
        LOG.info('MG47 stale play request rejected own=%s current=%s', own, latest)
        raise MusicError('Replaced by a newer /play.')
    return own


def still_current(music, track):
    return (getattr(music, 'current', None) is track
            and not getattr(music, '_request_skip', False)
            and getattr(music, 'state', None) != 'error')


def install(obj):
    """A pre-handler stops all prior playlist producers BEFORE dispatch of new /play.

    PTB executes blocking handler groups in sequence for a single Update.  The
    ContextVar snapshot is inherited by newly-created playlist feeder tasks and
    by the subsequent original /play callback. Older feeder tasks keep their
    earlier generation and are rejected in Music.enqueue.
    """
    if getattr(obj, '_play_epoch_guard_629473', False):
        return
    from telegram.ext import CommandHandler

    async def start_new_request(update, context):
        if not getattr(context, 'args', None):
            return None
        message = getattr(update, 'effective_message', None)
        chat = getattr(update, 'effective_chat', None)
        if message is None or chat is None:
            return None
        music = getattr(getattr(obj, 'r', None), 's', None)
        music = getattr(music, 'music', None)
        if music is None or getattr(music, 'chat_id', None) != chat.id:
            return None
        # Dedupe callbacks if the same update is dispatched again internally.
        update_id = getattr(update, 'update_id', None)
        if update_id is not None and getattr(music, '_play_guard_last_update', None) == update_id:
            _REQUEST_EPOCH.set(music._play_guard_epoch)
            return None
        # A new /play only retires running auto-playlists; the current track keeps
        # playing and the request is queued (stopping here caused dead silence).
        mix = getattr(obj, '_mix107', None)
        sessions = list(getattr(mix, 'sessions', {}).values()) if mix else []
        sessions = [s for s in sessions if getattr(s, 'chat', None) == chat.id]
        if not sessions:
            return None
        epoch = getattr(music, '_play_guard_epoch', 0) + 1
        music._play_guard_epoch = epoch
        music._play_guard_last_update = update_id
        _REQUEST_EPOCH.set(epoch)
        for session in sessions:
            session.closed = True
            event = getattr(session, 'event', None)
            if event is not None:
                event.set()
        for session in sessions:
            try:
                await asyncio.wait_for(session.close(), timeout=3)
            except Exception as exc:
                LOG.warning('playlist close kind=%s', type(exc).__name__)
            if mix.sessions.get(session.chat) is session:
                mix.sessions.pop(session.chat, None)
        # Old task content still cannot enter the new generation after stop.
        require_fresh(music, epoch)
        return None

    # Earlier than Mix107's -999951 and any ordinary /play CommandHandler.
    handler = CommandHandler('play', start_new_request, block=True)
    obj.r.app.add_handler(handler, group=-999_952)
    if callable(getattr(obj.r, 'wrap_handler', None)):
        obj.r.wrap_handler(handler)
    obj._play_epoch_guard_629473 = True
    LOG.info('MG47 /play isolation enabled; old playlist generations are rejected')
