"""Install after existing handlers; preserve observer order and accounting."""
from __future__ import annotations

import asyncio
import copy
import functools
import logging
from telegram.ext import CommandHandler, CallbackQueryHandler
from .rate import interactive

LOG = logging.getLogger('behanc.responsive52')


class PrivateTransfers:
    """A single admitted private upload, without occupying a PTB update slot.

    Original callback still performs every token/admin/size check. Admission
    is bounded before creating the task, so repeated MP4 uploads cannot create
    an unbounded set of tasks, temporary folders or authenticated clients.
    """

    def __init__(self, app, service):
        self.app, self.s = app, service
        self.task = None
        self.closed = False
        self.rejected = 0

    async def submit(self, original, update, context):
        if self.closed:
            return
        if self.task and not self.task.done():
            self.rejected += 1
            message = update.effective_message
            if message and self.s.gate.allow(('be52_upload_busy', message.chat.id), 1, 15):
                await message.reply_text('Screen · busy\nA private transfer is already running.')
            return
        # CallbackContext.args may be changed by later handler groups. A
        # shallow private copy preserves shared bot/chat data and isolates args.
        local = copy.copy(context)
        if getattr(context, 'args', None) is not None:
            local.args = list(context.args)

        async def work():
            token = interactive.set(True)
            try:
                await original(update, local)
            finally:
                interactive.reset(token)

        self.task = self.app.create_task(work(), update=update, name='behanc_private_transfer52')

    async def close(self):
        self.closed = True
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


def names(callback):
    seen = set()
    while callback is not None and id(callback) not in seen:
        seen.add(id(callback))
        yield getattr(callback, '__name__', '')
        yield getattr(callback, '__qualname__', '')
        callback = getattr(callback, '__wrapped__', None)


def install(app, service):
    if getattr(service, 'responsive52', None):
        return service.responsive52
    lane = PrivateTransfers(app, service)
    service.responsive52 = lane
    tagged = moved = 0
    for group in app.handlers.values():
        for handler in group:
            original = handler.callback
            if any('screen_private_video' in name for name in names(original)):
                def bind_transfer(callback):
                    @functools.wraps(callback)
                    async def submit(update, context):
                        return await lane.submit(callback, update, context)
                    return submit
                handler.callback = bind_transfer(original)
                moved += 1
            elif isinstance(handler, (CommandHandler, CallbackQueryHandler)):
                def bind_priority(callback):
                    @functools.wraps(callback)
                    async def priority(update, context):
                        token = interactive.set(True)
                        try:
                            return await callback(update, context)
                        finally:
                            interactive.reset(token)
                    return priority
                handler.callback = bind_priority(original)
                tagged += 1
    LOG.info('RESP52 installed | priority_handlers=%s private_upload_handlers=%s', tagged, moved)
    return lane
