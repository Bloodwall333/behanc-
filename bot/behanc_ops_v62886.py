"""BEHANC 6.28.86: bounded music admission, transparent safe janitor, passive loop metric.

No native/PCM, bitrate, FPS, Telegram limiter or database schema changes.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
from io import BytesIO
import json
import logging
import os
import re
from pathlib import Path
import shutil
import time
from typing import Callable

LOG = logging.getLogger("behanc.ops86")


def _config_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        return min(max(int(os.environ.get(name, default)), minimum), maximum)
    except (TypeError, ValueError):
        return default


def _normalized_query(update) -> str:
    txt = getattr(getattr(update, "effective_message", None), "text", "") or ""
    _, _, tail = txt.partition(" ")
    return " ".join(tail.casefold().split())[:256]


class BoundedMusicQueue:
    """One active task per (chat,user), up to five pending; bounded FIFO."""

    def __init__(self, *, max_pending=5, global_limit=2, clock=None):
        self.max_pending = max_pending
        self.global_gate = asyncio.Semaphore(global_limit)
        self.chat_locks = {}
        self.queues: dict[tuple[int, int], deque] = {}
        self.tasks: set[asyncio.Task] = set()
        self.clock = clock or time.monotonic
        self.error_reporter = None  # BEHANC_PLAY90 | restore visible, single error response
        self.accepted = 0
        self.duplicates = 0
        self.rejected = 0
        self.completed = 0
        self.errors = 0
        self.stopping = False
        self._last_started: dict[tuple[int, int], float] = {}

    def submit(self, callback: Callable, update, context) -> str:
        if self.stopping:
            return 'stopping'
        chat = getattr(update, 'effective_chat', None)
        user = getattr(update, 'effective_user', None)
        if not chat or not user:
            return 'invalid'
        key = (int(chat.id), int(user.id))
        query = _normalized_query(update)
        q = self.queues.get(key)
        if q is None:
            q = deque()
            self.queues[key] = q
        if any(item[0] == query for item in q) and query:
            self.duplicates += 1
            return 'duplicate'
        # Queue includes one active item; admit a bounded multi-search burst.
        if len(q) >= 1 + self.max_pending:
            self.rejected += 1
            return 'full'
        q.append((query, callback, update, context))
        self.accepted += 1
        if len(q) == 1:
            job = asyncio.create_task(self._worker(key), name='behanc86_music_'+str(key[1]))
            self.tasks.add(job)
            job.add_done_callback(self.tasks.discard)
        return 'accepted'

    async def _worker(self, key):
        try:
            while self.queues.get(key) and not self.stopping:
                q = self.queues[key]
                _, callback, update, context = q[0]
                # Respect v6.28.65 /play search's own (1 per 4s) gate.
                delay = self._last_started.get(key, -1000.0) + 4.15 - self.clock()
                if delay > 0:
                    await asyncio.sleep(delay)
                lock = self.chat_locks.setdefault(key[0], asyncio.Lock())
                try:
                    async with self.global_gate:
                        async with lock:
                            self._last_started[key] = self.clock()
                            try:
                                await callback(update, context)
                            except asyncio.CancelledError:
                                raise
                            except Exception as e:
                                # ApplicationHandlerStop is the original play handler's
                                # successful PTB short circuit, not a task failure.
                                from telegram.ext import ApplicationHandlerStop
                                if not isinstance(e, ApplicationHandlerStop):
                                    self.errors += 1
                                    LOG.warning('OPS90 PLAY | failed in queued handler: %s', type(e).__name__)
                                    # The protected PTB handler has already returned;
                                    # it cannot catch exceptions in this background task.
                                    # Report once through the existing Behanc notifier.
                                    if callable(self.error_reporter):
                                        try:
                                            await self.error_reporter(update, e)
                                        except asyncio.CancelledError:
                                            raise
                                        except Exception as report_error:
                                            LOG.warning('OPS90 PLAY | user notification unavailable (%s)', type(report_error).__name__)
                finally:
                    if self.queues.get(key):
                        self.queues[key].popleft()
                    self.completed += 1
        finally:
            self.queues.pop(key, None)
            if len(self._last_started) > 2048:
                threshold = self.clock() - 300
                self._last_started = {k:v for k,v in self._last_started.items() if v > threshold}
            if len(self.chat_locks) > 256:
                active_chats = {k[0] for k in self.queues}
                self.chat_locks = {k:v for k,v in self.chat_locks.items() if k in active_chats or v.locked()}

    def wrap(self, callback):
        @wraps(callback)
        async def admitted(update, context):
            query = _normalized_query(update)
            # BEHANC_PLAY90 | Music65 handles only textual searches. For URLs,
            # missing query and // references, it intentionally RETURNS so
            # the original /play URL handler in later PTB groups can run.
            # OPS86 erroneously raised ApplicationHandlerStop unconditionally,
            # silently blocking these legacy handlers.
            if not query or '://' in query or query.startswith('//'):
                LOG.debug('OPS90 PLAY | legacy handler pass-through')
                return
            outcome = self.submit(callback, update, context)
            if outcome != 'accepted':
                LOG.info('OPS90 PLAY | admission=%s', outcome)
            # Distinct textual searches keep the bounded FIFO; only the first
            # request causes worker execution and existing UI output.
            from telegram.ext import ApplicationHandlerStop
            raise ApplicationHandlerStop
        admitted._behanc86_music_gate = True
        return admitted

    async def close(self):
        self.stopping = True
        for task in tuple(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
        self.tasks.clear()
        self.queues.clear()


@dataclass(frozen=True)
class Removal:
    path: str
    size_bytes: int
    reason: str


def _active_fds() -> set[str]:
    """Best effort /proc file-descriptor inspection; caller skips on /proc failure."""
    result = set()
    proc = Path('/proc')
    for pid in proc.iterdir():
        if not pid.name.isdigit():
            continue
        for fd in (pid/'fd',):
            try:
                for link in fd.iterdir():
                    try:
                        p = os.readlink(link)
                    except (PermissionError, OSError):
                        continue
                    if p.startswith('/'):
                        result.add(p.removesuffix(' (deleted)'))
            except (PermissionError, OSError):
                continue
    return result


def list_stale_media(data_dir: Path, *, now=None, oldest_hours=48, max_dirs=4) -> list[Path]:
    """Only old direct children generated by tempfile.mkdtemp(prefix='music_','screen_')."""
    data_dir = Path(data_dir)
    if not data_dir.is_dir() or data_dir.is_symlink():
        return []
    now = time.time() if now is None else now
    out = []
    try:
        children = list(data_dir.iterdir())
    except OSError:
        return out
    for path in children:
        # tempfile.mkdtemp() uses exactly 8 random chars by default.
        # In particular, do not mistake persistent screen_cache/inbox dirs for temp media.
        if not re.fullmatch(r'(?:music|screen)_[a-zA-Z0-9_]{8}', path.name) or path.is_symlink() or not path.is_dir():
            continue
        if not all(c.isalnum() or c in '_-' for c in path.name):
            continue
        try:
            if now - path.stat().st_mtime < oldest_hours * 3600:
                continue
        except OSError:
            continue
        # Check all descendants; if modified during the past 48h, never touch.
        fresh = False
        count = 0
        try:
            for base, dirs, files in os.walk(path, followlinks=False):
                count += len(dirs) + len(files)
                if count > 1200:
                    fresh = True
                    break
                for item in dirs + files:
                    f = Path(base) / item
                    if f.is_symlink() or now - f.stat().st_mtime < oldest_hours * 3600:
                        fresh = True
                        break
                if fresh:
                    break
        except OSError:
            fresh = True
        if not fresh:
            out.append(path)
        if len(out) >= max_dirs:
            break
    return out


def sweep_media(data_dir: Path, *, active_dir=None, live_media=False,
                now=None, dry_run=True, allow_without_proc=False) -> list[Removal]:
    """Do not clean during screen/music; avoid active descriptors or recent media."""
    if live_media:
        return []
    data_dir = Path(data_dir).resolve()
    active_dir = Path(active_dir).resolve() if active_dir else None
    try:
        fds = _active_fds()
    except OSError:
        if not allow_without_proc:
            return []
        fds = set()
    removed = []
    for p in list_stale_media(data_dir, now=now):
        try:
            rp = p.resolve(strict=True)
            if p.is_symlink() or rp.parent != data_dir or rp == active_dir:
                continue
            # Keep if any opened file is inside this candidate.
            if any(f == str(rp) or f.startswith(str(rp) + '/') for f in fds):
                continue
            size = 0
            for base, dirs, files in os.walk(rp, followlinks=False):
                if any((Path(base)/d).is_symlink() for d in dirs):
                    size = -1; break
                for name in files:
                    f = Path(base)/name
                    if f.is_symlink():
                        size = -1; break
                    size += f.stat().st_size
                if size < 0: break
            if size < 0: continue
            record = Removal(str(rp), size, 'Stale tempfile-created media directory; all contents older than 48h, no active file descriptors')
            if not dry_run:
                # Revalidate immediately before mutation.
                if rp not in list_stale_media(data_dir, now=now, max_dirs=999):
                    continue
                shutil.rmtree(rp)
            removed.append(record)
        except (PermissionError, OSError):
            LOG.warning('Janitor skipped unsafe or unreadable candidate')
    return removed


class Ops86:
    """Installed only if the runtime64 integration is structurally recognized."""
    def __init__(self, owner_runtime):
        self.runtime = owner_runtime
        self.gate = BoundedMusicQueue(global_limit=_config_int('BEHANC_PLAY_SEARCH_SLOTS', 1, 1, 2))
        self.gate.error_reporter = self._play_failure
        self.task = None
        self.lag_task = None
        self.closed = False
        self.log_dir = Path(owner_runtime.s.config.data_dir).resolve().parent / '.behanc_ops86'
        self.last_report_at = 0.0
        self._audio_prev = None
        self._audio_low = 0
        self._last_audio_log = 0.0

    async def _play_failure(self, update, exc):
        # Do not retry or emit more API requests during a real flood control.
        # Never mistake a native/voice RPC cancellation for a normal search error.
        from telegram.error import RetryAfter
        if isinstance(exc, RetryAfter):
            LOG.warning('OPS90 PLAY | Telegram RetryAfter respected; no second send')
            return
        notifier = getattr(getattr(self.runtime, 'r', None), 'notify_error', None)
        if not callable(notifier):
            LOG.warning('OPS90 PLAY | existing BEHANC error notifier not available')
            return
        await notifier(update, exc, 'ops90.play')

    def wrap_play(self, callback):
        return self.gate.wrap(callback)

    def start(self):
        if self.lag_task is None:
            self.lag_task = asyncio.create_task(self._watch_lag(), name='behanc86_loop_health')
        # BEHANC_CONSOLIDATED_1_OPS86: music admission and lag observer retained.
        # Cleanup is owned by maintenance63 or the canonical coordinator.
        self.task = None

    async def close(self):
        self.closed = True
        if self.lag_task:
            self.lag_task.cancel()
            await asyncio.gather(self.lag_task, return_exceptions=True)
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self.gate.close()

    async def _watch_lag(self):
        # Passive; never sends Telegram requests or writes databases.
        previous = time.monotonic()
        last_log = 0.0
        while not self.closed:
            await asyncio.sleep(15)
            now = time.monotonic()
            lag = max(0.0, now - previous - 15)
            previous = now
            if lag > 2.0 and now - last_log > 90:
                last_log = now
                LOG.warning('OPS86 | event_loop_lag=%.2fs | music_active=%d | queued=%d',
                    lag, len(self.gate.tasks), sum(max(0, len(q)-1) for q in self.gate.queues.values()))
            # Passive PCM liveness estimate: /proc ffmpeg 'wchar' bytes, NOT
            # proof of audio received by a listener. Never restart or throttle.
            driver = getattr(getattr(self.runtime.s, 'voice', None), 'driver', None)
            tel = getattr(driver, 'telemetry', None) if driver else None
            screen = getattr(self.runtime.s, 'screen', None)
            music = getattr(self.runtime.s, 'music', None)
            if not (bool(getattr(screen,'busy',False)) or getattr(music,'current',None)):
                self._audio_prev = None
                self._audio_low = 0
                continue
            if not isinstance(tel, dict) or tel.get('ffmpeg_audio_observed') is not True:
                continue
            try:
                stamp = float(tel['telemetry_sample_time'])
                size = int(tel['ffmpeg_audio_output_bytes'])
            except (KeyError, TypeError, ValueError):
                continue
            if self._audio_prev is not None:
                prev_t,prev_bytes = self._audio_prev
                if 6 < stamp-prev_t < 90 and size >= prev_bytes:
                    rate = (size-prev_bytes)/(stamp-prev_t)
                    self._audio_low = self._audio_low+1 if rate < 100_000 else 0
                    if self._audio_low >= 3 and now-self._last_audio_log > 180:
                        self._last_audio_log = now
                        LOG.warning('OPS86 | PCM local write rate %.0f bytes/s below expected ~192000 B/s; verify pipeline; no automatic reset',rate)
            if self._audio_prev is None or stamp > self._audio_prev[0]:
                self._audio_prev = (stamp,size)

    async def _maintain(self):
        # Startup and periodic work deliberately delayed to avoid impacting polling.
        await asyncio.sleep(_config_int('BEHANC_OPS86_FIRST_DELAY', 1200, 60, 86400))
        while not self.closed:
            await self.maintain_once()
            await asyncio.sleep(_config_int('BEHANC_OPS86_INTERVAL', 3600, 1800, 86400))

    async def maintain_once(self):
        return []  # delegated to the canonical maintenance coordinator

    async def _report(self, items):
        self.log_dir.mkdir(parents=True, exist_ok=True)
        report = {
            'module':'BEHANC_OPS86',
            'created_utc': datetime.now(timezone.utc).isoformat(),
            'action':'deleted_confirmed_stale_temp_media_only',
            'files':[r.__dict__ for r in items],
            'total_bytes':sum(r.size_bytes for r in items),
            'reason':'Old music_/screen_ temporary directories, inactive and older than 48 hours',
            'no_app_data_deleted':True,
        }
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
        location = self.log_dir / ('Logs_Behanc_ops86_' + stamp + '.json')
        location.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
        try:
            owner = int(self.runtime.r.owner)
            data = BytesIO(location.read_bytes())
            data.name = location.name
            await asyncio.wait_for(
                self.runtime.r.bot.send_document(chat_id=owner, document=data,
                    caption=f'BEHANC | Limpeza conservadora: {len(items)} diretórios temporários, {report["total_bytes"]} bytes.'),
                timeout=12)
            self.last_report_at = time.time()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # No retries, no group message, no request flood. Report kept locally.
            LOG.warning('Cleanup report saved locally; private delivery unavailable: %s', type(exc).__name__)


def inspect_code(root: Path) -> dict:
    root = Path(root)
    bot = root/'bot'
    if not bot.is_dir():
        raise FileNotFoundError('Bot source not found')
    counts = {'python':0, 'markdown':0, 'pycache_dirs':0, 'pyc_files':0, 'patch_markers':0}
    for base, dirs, names in os.walk(bot):
        for d in dirs:
            if d == '__pycache__': counts['pycache_dirs'] += 1
        for n in names:
            if n.endswith('.py'): counts['python'] += 1
            if n.endswith('.md'): counts['markdown'] += 1
            if n.endswith('.pyc'): counts['pyc_files'] += 1
    return counts
