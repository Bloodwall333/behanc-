"""Low-overhead diagnostics that never initiate a voice connection."""
from __future__ import annotations
import asyncio
from collections import deque
import os
import resource
import time


class RuntimeHealth:
    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.samples = deque(maxlen=180)
        self.ticks = 0
        self.last_tick = 0.0
        self.listeners = []

    def add_listener(self, fn):
        """fn(now, lag) runs on every tick: the one event-loop beat every watchdog shares."""
        if fn not in self.listeners:
            self.listeners.append(fn)

    async def run(self):
        while True:
            expected = self.clock() + 1.0
            await asyncio.sleep(1.0)
            now = self.clock()
            lag = max(0.0, now - expected)
            self.samples.append(lag)
            self.last_tick = now
            self.ticks += 1
            for fn in tuple(self.listeners):
                try:
                    fn(now, lag)
                except Exception:
                    pass

    def snapshot(self):
        values = sorted(self.samples)
        p95 = values[int(0.95 * (len(values) - 1))] if values else 0.0
        rss = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
        return {'lag_p95_ms': round(1000*p95, 1),
                'lag_max_ms': round(1000*max(values), 1) if values else 0.0,
                'rss_peak_mb': rss,
                'sample_count': len(values),
                'tasks': len(asyncio.all_tasks()) if asyncio.get_event_loop().is_running() else 0,
                'pid': os.getpid()}
