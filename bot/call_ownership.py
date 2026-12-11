"""Single logical owner for one voice call; never share playback mutations.

Only Screen and Music obtain this lease. The MTProto worker is still protected by
its own OS flock and serialized RPCs, even if a command handler is cancelled.
"""
from __future__ import annotations

import asyncio
import time


class CallBusy(ValueError):
    pass


class CallOwnership:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._owner = None
        self._since = 0.0
        self._generation = 0

    @property
    def owner(self):
        return self._owner

    @property
    def generation(self):
        return self._generation

    def status(self):
        return {'owner': self._owner or 'idle', 'seconds': max(0, int(time.monotonic()-self._since)) if self._owner else 0,
                'generation': self._generation}

    async def claim(self, owner):
        if owner not in ('screen', 'music'):
            raise ValueError('Unrecognized call owner.')
        async with self._lock:
            if self._owner is not None and self._owner != owner:
                raise CallBusy(f'The call is reserved for {self._owner}. Stop it before starting {owner}.')
            if self._owner is None:
                self._owner = owner
                self._since = time.monotonic()
                self._generation += 1
            return self._generation

    async def release(self, owner, generation=None):
        async with self._lock:
            if self._owner == owner and (generation is None or generation == self._generation):
                self._owner = None
                self._since = 0.0
                return True
            return False

    def owns(self, owner, generation=None):
        return self._owner == owner and (generation is None or generation == self._generation)
