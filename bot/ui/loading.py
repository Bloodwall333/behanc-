"""'Loading…' placeholder for image commands: shown while the card renders, deleted after."""
from __future__ import annotations

import asyncio
import functools
import logging

LOG = logging.getLogger(__name__)
RENDER_COMMANDS = frozenset({'w', 'd', 'im', 'gc', 'actv', 'msg', 'cw', 'qw', 'ship', 'q', 'profile',
                             'reps', 'integrity', 'philosophy', 'sphilosophy', 'top', 'stats', 'rank',
                             'streak', 'recap', 'status', 'rewind', 'compare', 'hours',
                             'achievements', 'topmusic', 'css'})
_seen: dict[int, None] = {}  # recent update ids, insertion-ordered
HOLDERS: dict[tuple, object] = {}  # (chat_id, command message_id) -> placeholder, for progress edits


def _key(message):
    return getattr(message, 'chat_id', None), getattr(message, 'message_id', None)


def wrap(callback):
    @functools.wraps(callback)
    async def run(update, context):
        message = getattr(update, 'effective_message', None)
        uid = getattr(update, 'update_id', None)
        if message is None or uid in _seen:
            return await callback(update, context)  # a duplicate handler; one placeholder per update
        _seen[uid] = None
        if len(_seen) > 512:
            _seen.pop(next(iter(_seen)))
        async def show():
            # Sent alongside the render, not before it: the placeholder never adds latency.
            holder = await asyncio.wait_for(message.reply_text('Loading…', disable_notification=True), 4)
            HOLDERS[_key(message)] = holder
            return holder
        task = asyncio.create_task(show())
        try:
            return await callback(update, context)
        finally:
            HOLDERS.pop(_key(message), None)
            try:
                holder = await task
                HOLDERS.pop(_key(message), None)
                await holder.delete()
            except Exception as exc:
                LOG.debug('loading placeholder skipped: %s', type(exc).__name__)
    return run


def install(app) -> int:
    count = 0
    for handlers in app.handlers.values():
        for handler in handlers:
            names = getattr(handler, 'commands', None)
            if names and RENDER_COMMANDS.intersection(names) and not getattr(handler.callback, '_loading', False):
                handler.callback = wrap(handler.callback)
                handler.callback._loading = True
                count += 1
    return count
