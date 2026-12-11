"""Per-client update draining before Pyrogram storage closes. No global monkeypatch."""
from __future__ import annotations
import asyncio
import logging

LOG=logging.getLogger('media_guard.lifecycle41')


class Lifecycle:
    def __init__(self, client):
        self.client=client
        self.updates=client.handle_updates
        self.original_close=client.storage.close
        self.original_open=client.storage.open
        self.active=set()
        self.closing=False
        self.closed=False
        self.close_lock=asyncio.Lock()

    def observe(self, task):
        try:
            error=task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            LOG.warning('MG41 update task failed | error=%s',type(error).__name__)

    async def handle(self, *args, **kwargs):
        if self.closing or self.closed:
            return
        task=asyncio.current_task()
        self.active.add(task)
        task.add_done_callback(self.observe)
        try:
            return await self.updates(*args,**kwargs)
        finally:
            self.active.discard(task)

    async def open(self, *args, **kwargs):
        result=await self.original_open(*args,**kwargs)
        self.closing=False
        self.closed=False
        return result

    async def close(self, *args, **kwargs):
        async with self.close_lock:
            if self.closed:
                return
            if asyncio.current_task() in self.active:
                raise RuntimeError('Storage close requested from an active update task')
            self.closing=True
            pending=[task for task in self.active if not task.done()]
            if pending:
                _,remaining=await asyncio.wait(pending,timeout=5)
                for task in remaining:
                    task.cancel()
                # Cancellation is awaited BEFORE touching the SQLite connection.
                # A task ignoring cancellation keeps close pending instead of
                # closing a database underneath live work.
                await asyncio.gather(*pending,return_exceptions=True)
            result=await self.original_close(*args,**kwargs)
            self.closed=True
            return result


def attach(client):
    if getattr(client,'_mg41_lifecycle',None) is not None:
        return client
    for obj,name in ((client,'handle_updates'),(client.storage,'close'),(client.storage,'open')):
        if not callable(getattr(obj,name,None)):
            raise RuntimeError('Unsupported Pyrogram client lifecycle')
    guard=Lifecycle(client)
    client.handle_updates=guard.handle
    client.storage.close=guard.close
    client.storage.open=guard.open
    client._mg41_lifecycle=guard
    return client
