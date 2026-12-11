"""Priority-aware exclusive media slot with bounded metadata and cancellation safety.

Avoids starting two heavy transcodes at once on Android. Interactive /screen
work takes priority over pending background downloads without interrupting
an already running operation.
"""
import asyncio
from contextlib import asynccontextmanager
import time


class MediaWorkload:
    def __init__(self):
        self._condition = asyncio.Condition()
        self._queue = []
        self._sequence = 0
        self._active = False
        self.foreground = False
        self.last_wait = 0.0

    def status(self):
        return {'busy': self._active, 'foreground': self.foreground,
                'waiting': len(self._queue), 'last_wait_seconds': round(self.last_wait, 2)}

    @asynccontextmanager
    async def hold(self, foreground=False):
        began = time.monotonic()
        async with self._condition:
            self._sequence += 1
            ticket = (0 if foreground else 1, self._sequence)
            self._queue.append(ticket)
            try:
                while self._active or ticket != min(self._queue):
                    await self._condition.wait()
                self._queue.remove(ticket)
                self._active = True
                self.foreground = bool(foreground)
                self.last_wait = time.monotonic() - began
            except BaseException:
                if ticket in self._queue:
                    self._queue.remove(ticket)
                self._condition.notify_all()
                raise
        try:
            yield
        finally:
            async with self._condition:
                self._active = False
                self.foreground = False
                self._condition.notify_all()


@asynccontextmanager
async def media_slot(service, foreground=False):
    workload = getattr(service, 'workload', None)
    if workload is None:
        yield
    else:
        async with workload.hold(foreground):
            yield
