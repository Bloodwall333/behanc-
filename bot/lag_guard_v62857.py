"""BEHANC 6.28.57: low-overhead stalls/handler observation, isolated media lane.

Does not change PTB update scheduling, media semantics, credentials or any DB.
"""
from __future__ import annotations

import asyncio
from collections import Counter, deque
from contextlib import asynccontextmanager
import functools
import logging
import os
from pathlib import Path
import resource
import sys
import threading
import time
import traceback

STARTUP_GRACE = float(os.environ.get('BEHANC_LAG_STARTUP_GRACE', '90'))
LOG = logging.getLogger('media_guard.lag57')
def _image_limit():
    try: return max(1, min(3, int(os.environ.get('BEHANC57_IMAGE_SLOTS', '2'))))
    except (ValueError, TypeError): return 2

IMAGE_LIMIT = _image_limit()
_image_semaphore = None
_image_loop = None

@asynccontextmanager
async def image_lane():
    """Limits concurrent large Pillow jobs without limiting incoming updates."""
    global _image_semaphore, _image_loop
    loop = asyncio.get_running_loop()
    if _image_loop is not loop:
        _image_loop = loop
        _image_semaphore = asyncio.Semaphore(IMAGE_LIMIT)
    async with _image_semaphore:
        yield


def _safe_frame(frame):
    # No args, file paths, user content or arbitrary code lines in diagnostics.
    return f'{Path(frame.filename).name}:{frame.lineno}:{frame.name}'


class LagWatch:
    def __init__(self, app, service=None):
        self.app = app
        self.service = service
        self.closed = False
        self.start_at = time.monotonic()
        self._beat = time.monotonic()
        self._loop_ident = threading.get_ident()
        self._closing = threading.Event()
        self._observed = threading.Event()
        self._sample = None
        self._sample_lock = threading.Lock()
        self.high_lag = 0.0
        self.count = 0
        self.samples = deque(maxlen=120)
        self.slow = Counter()
        self.beat_task = None
        self.sampling_thread = None

    def start(self):
        # Called from run(cfg) when the existing loop is already active.
        self._born = time.monotonic()
        shared = getattr(getattr(self.service, 'runtime_health', None), 'add_listener', None)
        if shared is not None:
            shared(self._on_beat)   # one shared 1 s loop beat instead of a private 0.25 s task
        else:
            self.beat_task = asyncio.create_task(self._tick(), name='be57_event_loop_watchdog')
        self.sampling_thread = threading.Thread(target=self._thread, name='be57_stack_sampler', daemon=True)
        self.sampling_thread.start()
        return self

    def _thread(self):
        interval = 1.0
        while not self._closing.wait(interval):
            # Reads a monotonic timestamp only. Never interacts with PTB from a thread.
            delta = time.monotonic() - self._beat
            if delta < 1.5 or self._observed.is_set():
                continue
            frame = sys._current_frames().get(self._loop_ident)
            if frame is not None:
                snapshot = traceback.extract_stack(frame, limit=14)
                names = tuple(_safe_frame(f) for f in snapshot[-8:])
                with self._sample_lock:
                    self._sample = names
                self._observed.set()

    def _on_beat(self, now, lag):
        self._beat = now
        self.samples.append(lag)
        if lag >= 1.5 and now - self._born < STARTUP_GRACE:
            # First imports at boot stall the loop once; not an incident.
            self.samples.append(0.0)
        elif lag >= 1.5:
            self.count += 1
            self.high_lag = max(self.high_lag, lag)
            with self._sample_lock:
                snapshot = self._sample or ()
                self._sample = None
            queue = getattr(self.app, 'update_queue', None)
            size = queue.qsize() if queue is not None else -1
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
            LOG.warning('LAG57 | event_loop_lag=%.2fs | peak_rss=%.1fMiB | update_queue=%s | '
                        'tasks=%s | sampled_stack=%s', lag, rss, size,
                        len(asyncio.all_tasks()), ' > '.join(snapshot) if snapshot else 'not_captured')
        self._observed.clear()

    async def _tick(self):
        # Fallback only: normally the shared RuntimeHealth beat calls _on_beat.
        expected = time.monotonic()
        while True:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            lag = max(0.0, now - expected - 1.0)
            expected = now
            self._on_beat(now, lag)

    async def close(self):
        if self.closed:
            return
        self.closed=True
        self._closing.set()
        if self.beat_task:
            self.beat_task.cancel()
            await asyncio.gather(self.beat_task, return_exceptions=True)
        if self.sampling_thread:
            await asyncio.to_thread(self.sampling_thread.join, 0.6)


def install(app, service):
    """Observe callbacks without changing ordering, block flags or result values."""
    if getattr(service, 'lag57', None) is not None:
        return service.lag57
    guard = LagWatch(app, service)
    service.lag57 = guard
    seen = 0
    # No parallel tasks created for messages; account only total handler wall time.
    from telegram.ext import CommandHandler, MessageHandler
    for group in tuple(app.handlers.values()):
        for handler in tuple(group):
            if not isinstance(handler, (CommandHandler, MessageHandler)):
                continue
            callback = handler.callback
            if not asyncio.iscoroutinefunction(callback):
                continue
            name = ','.join(sorted(getattr(handler,'commands',()) or ())) if isinstance(handler,CommandHandler) else 'message'
            def wrap(original, label):
                @functools.wraps(original)
                async def observed(update, context):
                    start=time.monotonic()
                    try:
                        return await original(update,context)
                    finally:
                        took=time.monotonic()-start
                        if took >= 3:
                            guard.slow[label]+=1
                            # Wall clock time includes Telegram network waits; not proof of event-loop block.
                            LOG.warning('LAG57 HANDLER | kind=%s | elapsed=%.2fs | cause=unknown',label[:55],took)
                return observed
            handler.callback=wrap(callback,name or 'command')
            seen+=1
    guard.start()
    LOG.info('LAG57 enabled | observed_handlers=%s | image_slots=%d',seen,IMAGE_LIMIT)
    return guard
