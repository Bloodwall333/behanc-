"""Independent FIFO for long-running API commands.

No Telegram import or external resources: this queue can be tested locally and
is not coupled to a particular provider. One resident task per active module.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Awaitable

LOG = logging.getLogger('behanc.serial')

class QueueFullError(Exception):
    pass

class QueueClosedError(Exception):
    pass

class SerialQueue:
    def __init__(self, name: str, max_pending: int = 10):
        if not (1 <= max_pending <= 50):
            raise ValueError('max_pending out of range')
        self.name = name
        self._items: asyncio.Queue = asyncio.Queue(maxsize=max_pending)
        self._worker: asyncio.Task | None = None
        self._closed = False
        self._active = False
        self.completed = 0
        self.failed = 0
        self.last_wait_ms = 0

    @property
    def queued(self) -> int:
        return self._items.qsize()

    @property
    def active(self) -> bool:
        return self._active

    def submit(self, job: Callable[[], Awaitable[None]]) -> int:
        """Accept a coroutine factory, returning the queue position (incl. active).

        Does not block the handler, nor start a provider request before its turn.
        """
        if self._closed:
            raise QueueClosedError(self.name)
        if self._items.full():
            raise QueueFullError(self.name)
        position = self._items.qsize() + int(self._active) + 1
        self._items.put_nowait((time.monotonic(), job))
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run(), name='behanc_serial_' + self.name)
        return position

    async def _run(self):
        try:
            while True:
                queued_at, callback = await self._items.get()
                try:
                    self.last_wait_ms = round((time.monotonic() - queued_at) * 1000)
                    self._active = True
                    LOG.info('queue=%s wait_ms=%d depth=%d',self.name,self.last_wait_ms,self.queued)
                    await callback()
                    self.completed += 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.failed += 1
                    LOG.warning('queue=%s job_failed type=%s', self.name, type(exc).__name__)
                finally:
                    self._active = False
                    self._items.task_done()
        finally:
            self._active = False

    async def close(self):
        self._closed = True
        if self._worker is not None and not self._worker.done():
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        while True:
            try:
                self._items.get_nowait()
                self._items.task_done()
            except asyncio.QueueEmpty:
                break
        self._worker = None
