"""Bounded task recovery. Never starts a second copy of a running task."""
from __future__ import annotations
import asyncio
from collections import deque
import logging
import random
import time

LOG = logging.getLogger('media_guard.supervisor')


class TaskSupervisor:
    def __init__(self, *, max_failures=4, window=600, max_backoff=120, rest=900, clock=time.monotonic):
        self.max_failures = max_failures
        self.window = window
        self.max_backoff = max_backoff
        self.rest = rest
        self.clock = clock
        self.states = {}

    async def run(self, name, factory, reporter=None):
        failures = deque()
        while True:
            try:
                self.states[name] = {'status': 'running', 'failures': len(failures)}
                await factory()
                # Unexpected normal exit from a service is a failure, too.
                raise RuntimeError('Background service returned unexpectedly')
            except asyncio.CancelledError:
                self.states[name] = {'status': 'stopped', 'failures': len(failures)}
                raise
            except Exception as exc:
                now = self.clock()
                failures.append(now)
                while failures and now - failures[0] > self.window:
                    failures.popleft()
                if reporter:
                    try:
                        await asyncio.wait_for(reporter(f'background_{name}', exc), timeout=8)
                    except Exception:
                        LOG.exception('Could not record %s failure', name)
                if len(failures) >= self.max_failures:
                    LOG.error('Service %s circuit breaker tripped (%s errors)', name, len(failures))
                    self.states[name] = {'status': 'circuit_open', 'failures': len(failures),
                                         'last_error': type(exc).__name__, 'retry_seconds': self.rest}
                    # Rest, then try again: returning here left media deletion, feeds or
                    # music dead until someone restarted the whole bot.
                    await asyncio.sleep(self.rest)
                    failures.clear()
                    continue
                delay = min(self.max_backoff, 2 ** min(len(failures), 7))
                delay *= random.uniform(0.85, 1.15)
                self.states[name] = {'status': 'backoff', 'failures': len(failures),
                                     'last_error': type(exc).__name__, 'retry_seconds': round(delay, 1)}
                LOG.warning('Restarting %s after %s in %.1fs', name, type(exc).__name__, delay)
                await asyncio.sleep(delay)
