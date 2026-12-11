"""Low-overhead MTProto reachability monitoring for idle calls.

Avoids interrupting active streams, distinguishes local DNS failures from
native MTProto failures, honors flood wait, and bounds self-healing attempts.
The worker call membership callback remains authoritative when it fires;
a successful MTProto probe proves connectivity, not remote audio playback.
"""
from __future__ import annotations

import asyncio
import os
import socket
import time


def _setting(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if minimum <= value <= maximum else default


async def _dns_resolves():
    """Check external DNS only after a failed MTProto probe, without blocking asyncio."""
    try:
        await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, 'api.telegram.org', 443), timeout=6
        )
        return True
    except asyncio.CancelledError:
        raise
    except (OSError, asyncio.TimeoutError):
        return False


class IdleCallVerifier:
    def __init__(self, *, clock=time.monotonic, interval=None, threshold=None,
                 dns_check=_dns_resolves):
        self.clock = clock
        self.interval = (interval if interval is not None else
                         _setting('VOICE_IDLE_PROBE_SECONDS', 90, 30, 900))
        self.threshold = (threshold if threshold is not None else
                          _setting('VOICE_IDLE_PROBE_FAILURES', 3, 2, 6))
        self.rejoin_delay = _setting('VOICE_IDLE_REJOIN_DELAY', 45, 30, 300)
        self.recycle_cooldown = _setting('VOICE_IDLE_RECYCLE_COOLDOWN', 900, 300, 7200)
        self.dns_check = dns_check
        self.next_due = self.clock() + self.interval
        self.last_recycle = -float('inf')
        self.failures = 0
        self.checks = 0
        self.last_status = 'pending'
        self.last_error = ''

    def reset(self, now=None):
        self.failures = 0
        self.next_due = (self.clock() if now is None else now) + self.interval

    async def check(self, driver, chat_id, now=None):
        now = self.clock() if now is None else now
        probe = getattr(driver, 'probe', None)
        if now < self.next_due or not callable(probe):
            return 'skip'
        self.next_due = now + self.interval
        self.checks += 1
        try:
            result = await asyncio.wait_for(probe(chat_id), timeout=24)
            if isinstance(result, dict) and result.get('skipped'):
                return 'skip'
            reachable = isinstance(result, dict) and result.get('reachable') is True
            joined = isinstance(result, dict) and result.get('joined') is not False
            self.last_error = str(result.get('detail', '') if isinstance(result, dict) else '')[:70]
            if reachable and joined:
                self.failures = 0
                self.last_status = 'reachable'
                return 'ok'
            if reachable and not joined:
                self.last_error = 'call_not_joined'
                # A connected transport cannot guarantee in-call membership.
                # The native LEAVE_CALL update and worker state take precedence.
                reachable = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            delay = getattr(exc, 'retry_after', 0)
            if getattr(exc, 'permanent', False):
                self.last_status = 'auth_error'
                self.next_due = now + max(self.interval, 3600)
                return 'deferred'
            if isinstance(delay, (int, float)) and delay > 0:
                self.last_status = 'flood_cooldown'
                self.next_due = now + max(self.interval, min(int(delay) + 5, 86400))
                return 'deferred'
            self.last_error = type(exc).__name__[:70]
            reachable = False
        # When Android/PRoot DNS goes offline, recycling a valid native session
        # causes a futile startup storm. Defer instead; probe again later.
        if not reachable and not await self.dns_check():
            self.failures = 0
            self.last_status = 'dns_offline'
            self.next_due = now + min(self.interval, 90)
            return 'offline'
        self.failures += 1
        self.last_status = 'unreachable'
        if self.failures < self.threshold:
            return 'suspected'
        if now - self.last_recycle < self.recycle_cooldown:
            self.next_due = max(self.next_due, self.last_recycle + self.recycle_cooldown)
            self.last_status = 'recovery_cooldown'
            return 'deferred'
        return 'recover'

    def mark_recycled(self, now=None):
        now = self.clock() if now is None else now
        self.last_recycle = now
        self.reset(now)
