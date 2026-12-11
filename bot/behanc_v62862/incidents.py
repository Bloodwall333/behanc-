"""Bounded incident ingestion, redaction and deduplication without chat spam."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import logging
import os
import re
import threading
import time
import traceback

TOKEN = re.compile(r'(?<!\d)\d{5,15}:[A-Za-z0-9_-]{25,}|\b(?:sk-proj-|gsk_)[A-Za-z0-9_-]{12,}')
PRIVATE = re.compile(r'(?i)(authorization|api[_-]?hash|session[_-]?string|password|passwd|secret|token|api[_-]?key)(\s*[:=]\s*)([^\s,;]+)')


class Incidents:
    def __init__(self, store):
        self.store = store
        self.loop = asyncio.get_running_loop()
        self.thread = threading.get_ident()
        self.queue = asyncio.Queue(maxsize=512)
        self.task = None
        self.closed = False
        self.dropped = 0
        self.failed = 0
        self.recent = OrderedDict()
        self.secrets = tuple(sorted({v for k, v in os.environ.items()
            if len(v) >= 6 and re.search(r'TOKEN|PASSWORD|SECRET|API_KEY|API_HASH|SESSION_STRING', k)}, key=len, reverse=True))
        self.logger = logging.getLogger('behanc.incidents62')

    def redact(self, value):
        value = str(value)
        for secret in self.secrets:
            value = value.replace(secret, '[redacted]')
        value = TOKEN.sub('[redacted]', value)
        value = PRIVATE.sub(r'\1\2[redacted]', value)
        # Remove query credentials on signed or provider URLs.
        return re.sub(r'(?i)([?&](?:key|token|sig|signature|access_token)=)[^&\s]+', r'\1[redacted]', value)

    def sensitive(self, value):
        return bool(TOKEN.search(value) or any(secret in value for secret in self.secrets))

    def capture(self, area, error, chat_id=None):
        kind = type(error).__name__ if isinstance(error, BaseException) else 'recorded'
        if isinstance(error, BaseException):
            detail = ''.join(traceback.format_exception(type(error), error, error.__traceback__))
        else:
            detail = str(error)
        detail = self.redact(detail)[:4000]
        area = str(area)[:90]
        try:
            chat_id = int(chat_id) if chat_id is not None else None
        except (ValueError, TypeError):
            chat_id = None
        # Keep different chats separate; collapse addresses and volatile timings.
        fingerprint = re.sub(r'0x[0-9a-fA-F]+|\b\d{10,}\b', '#', detail)
        ref = hashlib.sha256(f'{area}|{chat_id}|{kind}|{fingerprint}'.encode()).hexdigest()[:12]
        row = (ref, area, chat_id, kind, detail, int(time.time()), int(time.time()))

        def put():
            if self.closed:
                return
            self.recent[ref] = row
            self.recent.move_to_end(ref)
            while len(self.recent) > 128:
                self.recent.popitem(last=False)
            try:
                self.queue.put_nowait(row)
            except asyncio.QueueFull:
                self.dropped += 1
        if threading.get_ident() == self.thread:
            put()
        elif not self.loop.is_closed():
            self.loop.call_soon_threadsafe(put)
        return ref

    async def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self.run(), name='behanc62_incidents')

    async def flush(self):
        rows = []
        while len(rows) < 64:
            try:
                rows.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        if not rows:
            return
        try:
            await self.store.incidents(rows)
        except Exception as exc:
            self.failed += len(rows)
            # Local redacted logging is still available if the database is full/locked.
            self.logger.error('incident persistence unavailable: %s; lost_batch=%d', type(exc).__name__, len(rows))
        finally:
            for _ in rows:
                self.queue.task_done()

    async def run(self):
        ticks = 0
        while True:
            await asyncio.sleep(1)
            await self.flush()
            ticks += 1
            if ticks % 1800 == 0:
                try:
                    await self.store.prune()
                except Exception as exc:
                    self.capture('incident_retention', exc)

    async def close(self):
        self.closed = True
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        while not self.queue.empty():
            await self.flush()


class CaptureHandler(logging.Handler):
    def __init__(self, index):
        super().__init__(level=logging.WARNING)
        self.index = index

    def emit(self, record):
        if record.name.startswith('behanc.incidents62'):
            return
        try:
            detail = record.getMessage()
            relevant = record.levelno >= logging.ERROR or record.exc_info or re.search(
                r'error|failure|failed|exception|unavailable|lag=|slow|timeout|ShellError|SourceUnavailable', detail, re.I)
            if not relevant:
                return
            if record.exc_info:
                detail += '\n' + ''.join(traceback.format_exception(*record.exc_info))
            self.index.capture('log.' + record.name, detail)
        except Exception:
            # Logging must never become a second failure path.
            self.index.failed += 1

