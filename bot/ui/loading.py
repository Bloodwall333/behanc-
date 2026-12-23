"""'Loading…' placeholder for image commands: shown while a slow card renders, deleted after."""
from __future__ import annotations

import asyncio
import functools
import logging

from .. import answers

LOG = logging.getLogger(__name__)
RENDER_COMMANDS = frozenset({'w', 'd', 'im', 'gc', 'actv', 'msg', 'cw', 'qw', 'ship', 'q', 'profile',
                             'reps', 'integrity', 'philosophy', 'sphilosophy', 'top', 'stats', 'rank',
                             'streak', 'recap', 'status', 'rewind', 'compare', 'hours',
                             'achievements', 'topmusic', 'css'})
# A card that is ready sooner needs no placeholder: that is two API calls and one
# of the 18 messages a group gets per minute saved.
DELAY = 0.8
_seen: dict[int, None] = {}  # recent update ids, insertion-ordered
HOLDERS: dict[tuple, object] = {}  # (chat_id, command message_id) -> placeholder, for progress edits
_tasks: set[asyncio.Task] = set()


def _key(message):
    return getattr(message, 'chat_id', None), getattr(message, 'message_id', None)


async def _placeholder(message, done):
    """Runs beside the render and never delays it. Once the send has started it is
    always followed by the delete, so a slow network cannot leave it behind."""
    answers.hide()
    try:
        await asyncio.wait_for(done.wait(), DELAY)
        return
    except asyncio.TimeoutError:
        pass
    chat = getattr(message, 'chat', None)
    limiter = getattr(message.get_bot(), 'rate_limiter', None) if hasattr(message, 'get_bot') else None
    free = getattr(limiter, 'free', None)
    if getattr(chat, 'type', None) == 'private' or (free is not None and not free(message.chat_id)):
        return
    try:
        holder = await message.reply_text('Loading…', disable_notification=True)
    except Exception as exc:
        LOG.debug('loading placeholder skipped: %s', type(exc).__name__)
        return
    if not done.is_set():
        HOLDERS[_key(message)] = holder
        await done.wait()
        HOLDERS.pop(_key(message), None)
    for pause in (2, 10, 30, 0):
        try:
            await holder.delete()
            return
        except Exception as exc:
            LOG.debug('loading placeholder not deleted yet: %s', type(exc).__name__)
            if 'not found' in str(exc).lower():
                return
        await asyncio.sleep(pause)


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
        done = asyncio.Event()
        task = asyncio.create_task(_placeholder(message, done), name='behanc_loading')
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        try:
            return await callback(update, context)
        finally:
            done.set()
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
