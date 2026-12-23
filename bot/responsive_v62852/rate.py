"""Rate limits for publications, separately from queries and moderation.

Uses PTB's public BaseRateLimiter interface. No extra HTTP client, session or
poller. Never retries a request with an unknown delivery outcome.
"""
from __future__ import annotations

import asyncio
from collections import deque
from contextvars import ContextVar
import math
import os
import logging
import time

from telegram.error import RetryAfter
from telegram.ext import BaseRateLimiter

from .. import answers

interactive = ContextVar('behanc_interactive52', default=False)
LOG = logging.getLogger('behanc.responsive83')


def retry_seconds(exc):
    value = exc.retry_after
    return float(value.total_seconds() if hasattr(value, 'total_seconds') else value)


def publication(endpoint):
    name = endpoint.lower().replace('_', '')
    return name.startswith(('send', 'forward', 'copy')) and name != 'sendchataction'


def message_cost(endpoint, data):
    name = endpoint.lower().replace('_', '')
    if name == 'sendmediagroup':
        values = data.get('media')
    elif name in ('forwardmessages', 'copymessages'):
        values = data.get('message_ids')
    else:
        return 1
    return max(1, len(values)) if isinstance(values, (list, tuple)) else 1


class Window:
    """Exact rolling window. Canceled waiters consume no future reservation."""

    def __init__(self, maximum, period, clock=time.monotonic, sleep=asyncio.sleep):
        self.maximum, self.period = maximum, period
        self.clock, self.sleep = clock, sleep
        self.used = deque()
        self.lock = asyncio.Lock()
        self.last = clock()

    async def acquire(self, cost=1, reserve=0):
        capacity = self.maximum - max(0, min(self.maximum - 1, reserve))
        # Valid Telegram albums contain <=10 messages; no request may wait
        # forever because its cost is larger than the configured capacity.
        if cost > capacity:
            raise ValueError('Publication exceeds the transport window capacity')
        while True:
            async with self.lock:
                now = self.clock()
                self.last = now
                while self.used and self.used[0][0] <= now - self.period:
                    self.used.popleft()
                used = sum(n for _, n in self.used)
                if used + cost <= capacity:
                    self.used.append((now, cost))
                    return
                needed = used + cost - capacity
                freed = 0
                for at, count in self.used:
                    freed += count
                    if freed >= needed:
                        delay = max(.001, at + self.period - now)
                        break
            await self.sleep(delay)


class ResponsiveLimiter(BaseRateLimiter):
    """18 messages/minute/group; 4 slots reserved for command responses.

    getChatMember/deleteMessage/editMessage* do not consume publication slots.
    All requests still share a conservative 25 requests/second ceiling. A real
    Telegram 429 establishes a global cooldown and is returned immediately,
    rather than holding update handlers across repeated sleeps of minutes.
    """

    def __init__(self, *, clock=time.monotonic, sleep=asyncio.sleep):
        self.clock, self.sleep = clock, sleep
        self.global_window = Window(25, 1, clock, sleep)
        self.groups, self.background, self.chats = {}, {}, {}
        # A RetryAfter for one chat is not evidence that every other chat is
        # blocked. Store scoped expiries; never retry the request automatically.
        self.cooldown_until = 0.0       # global only, for backward compatibility
        self.chat_cooldowns = {}         # str(chat_id) -> monotonic deadline
        self.method_cooldowns = {}       # normalized endpoint -> deadline
        self.recent_flood_scopes = deque(maxlen=40)
        self.local_blocks = 0
        self.requests = self.floods = 0
        self.wait_ms = 0.0

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    def window(self, mapping, key, count, period):
        if len(mapping) > 512:
            now = self.clock()
            for old, window in tuple(mapping.items()):
                if old != key and now - window.last > max(120, period * 2):
                    mapping.pop(old, None)
        if key not in mapping:
            mapping[key] = Window(count, period, self.clock, self.sleep)
        return mapping[key]

    def free(self, chat_id):
        """True when a message to this chat would leave now and leave room for more."""
        now = self.clock()
        for mapping, key, keep in ((self.groups, chat_id, 6), (self.chats, (chat_id, 'publish'), 1)):
            window = mapping.get(key)
            if window is not None:
                used = sum(n for at, n in window.used if at > now - window.period)
                if used + keep >= window.maximum:
                    return False
        return True

    @staticmethod
    def endpoint_name(endpoint):
        return str(endpoint).lower().replace('_', '')

    def cooldown(self, endpoint=None, data=None):
        """Raise a local RetryAfter only for the affected scope.

        Telegram 429 responses are always propagated. This local gate only
        prevents requests that are known to be premature for a given chat or
        method; it never claims to waive any server-side flood restriction.
        """
        now = self.clock()
        name = self.endpoint_name(endpoint or '')
        if name in ('getwebhookinfo', 'deletewebhook', 'getupdates', 'getme'):
            return
        cid = (data or {}).get('chat_id')
        deadline = self.cooldown_until
        if cid is not None:
            deadline = max(deadline, self.chat_cooldowns.get(str(cid), 0.0))
        else:
            deadline = max(deadline, self.method_cooldowns.get(name, 0.0))
        remaining = deadline - now
        if remaining > 0:
            self.local_blocks += 1
            raise RetryAfter(max(1, math.ceil(remaining)))

    def observe_retry(self, endpoint, data, exc):
        """One Telegram 429 quarantines its chat or method, not the whole bot.

        Several independent failing scopes within 30 seconds are evidence of
        a wider restriction; then impose an actual global local cooldown.
        """
        now = self.clock()
        delay = max(1.0, retry_seconds(exc)) + .1
        deadline = now + delay
        cid = (data or {}).get('chat_id')
        name = self.endpoint_name(endpoint)
        if cid is not None:
            key = ('chat', str(cid))
            self.chat_cooldowns[key[1]] = max(self.chat_cooldowns.get(key[1], 0.0), deadline)
        else:
            key = ('method', name)
            self.method_cooldowns[name] = max(self.method_cooldowns.get(name, 0.0), deadline)
        while self.recent_flood_scopes and self.recent_flood_scopes[0][0] < now - 30:
            self.recent_flood_scopes.popleft()
        self.recent_flood_scopes.append((now, key))
        # Independent flood errors in several scopes suggest a Telegram-wide
        # restriction. Do not assume that from a single group or endpoint.
        if len({item[1] for item in self.recent_flood_scopes}) >= 3:
            self.cooldown_until = max(self.cooldown_until, deadline)
            LOG.warning('RATE83 | MULTISCOPE 429 | global cooldown %.0fs', delay)
        # Prune only expired entries; never delete an active restriction.
        if len(self.chat_cooldowns) > 512:
            self.chat_cooldowns = {k: v for k, v in self.chat_cooldowns.items() if v > now}
        if len(self.method_cooldowns) > 128:
            self.method_cooldowns = {k: v for k, v in self.method_cooldowns.items() if v > now}
        LOG.warning('RATE83 | Telegram HTTP 429 | scope=%s | seconds=%.0f', key[0], delay)

    async def process_request(self, callback, args, kwargs, endpoint, data, rate_limit_args):
        # Local chat/method restrictions never suppress polling bootstrap.
        # Telegram's genuine 429 is always handled through observe_retry.
        name = self.endpoint_name(endpoint)
        self.cooldown(endpoint, data)
        started = self.clock()
        cid = data.get('chat_id')
        try:
            numeric = int(cid)
        except (TypeError, ValueError):
            numeric = None
        group = cid is not None and (numeric is None or numeric < 0)
        name = endpoint.lower().replace('_', '')
        if publication(endpoint) and cid is not None:
            cost = message_cost(endpoint, data)
            if group:
                if not interactive.get():
                    await self.window(self.background, cid, 14, 60).acquire(cost)
                await self.window(self.groups, cid, 18, 60).acquire(cost)
            # One API publication request/s/chat on average; album messages are already
            # individually counted in the minute window above.
            # Three in three seconds: same average, but a card no longer waits a
            # full second behind the message sent right before it.
            await self.window(self.chats, (cid, 'publish'), 3, 3).acquire()
        elif cid is not None and name.startswith('editmessage'):
            await self.window(self.chats, (cid, 'edit'), 1, 1).acquire()
        try:
            reserve = max(0, min(5, int(os.getenv('MG_CALLBACK_RESERVE', '3'))))
        except (ValueError, TypeError):
            reserve = 3
        await self.global_window.acquire(reserve=0 if name == 'answercallbackquery' else reserve)
        self.cooldown(endpoint, data)  # Recheck after window wait.
        self.wait_ms += max(0, self.clock() - started) * 1000
        self.requests += 1
        try:
            result = await callback(*args, **kwargs)
        except RetryAfter as exc:
            self.floods += 1
            self.observe_retry(endpoint, data, exc)
            answers.note(endpoint, exc)
            raise
        except Exception as exc:
            answers.note(endpoint, exc)
            raise
        answers.note(endpoint)
        return result

    def diagnostics(self):
        now = self.clock()
        active_chat = sum(v > now for v in self.chat_cooldowns.values())
        active_method = sum(v > now for v in self.method_cooldowns.values())
        return dict(requests=self.requests, server_429=self.floods,
                    local_blocks=self.local_blocks, local_wait_ms=round(self.wait_ms),
                    active_chat_cooldowns=active_chat,
                    active_method_cooldowns=active_method,
                    server_cooldown_s=max(0, round(self.cooldown_until-now, 1)))

