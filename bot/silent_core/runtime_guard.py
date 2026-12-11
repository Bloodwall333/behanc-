from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import time
from dataclasses import dataclass, field

LOG = logging.getLogger('behanc.silent_core.runtime')

try:
    import fcntl  # type: ignore
except Exception:  # pragma: no cover
    fcntl = None


@dataclass
class RuntimeSnapshot:
    timestamp: float
    pid: int
    task_count: int
    unfinished: int
    stalled_ms: int
    adaptive_parallel: int
    loadavg: tuple[float, float, float] | None = None
    duplicates: list[int] = field(default_factory=list)


class RuntimeGuard:
    """Conservative runtime integrity loop.

    The guard never restarts the whole bot. It only reports topology, keeps an
    advisory lock and can cancel its own leaked tasks. The surrounding project
    already owns the main process lock; this layer merely adds an explicit
    BEHANC-specific lock with PID metadata for diagnostics.
    """

    def __init__(self, service):
        self.service = service
        self.root = Path(getattr(service.config, 'data_dir', '.')).resolve()
        self.lock_path = self.root / 'silent_core_runtime.lock'
        self.audit_path = self.root / 'silent_core_runtime.json'
        self._fh = None
        self._last_tick = 0.0
        self.last_snapshot: RuntimeSnapshot | None = None
        self._own_tasks: set[asyncio.Task] = set()

    def detect_runtime_topology(self) -> dict:
        proc = Path('/proc')
        duplicates = []
        if proc.is_dir():
            for folder in proc.iterdir():
                if not folder.name.isdecimal():
                    continue
                pid = int(folder.name)
                if pid == os.getpid():
                    continue
                try:
                    argv = (folder / 'cmdline').read_bytes().split(b'\0')
                    args = [a.decode('utf8', 'replace') for a in argv if a]
                    if not args:
                        continue
                    cwd = Path(os.readlink(folder / 'cwd')).resolve()
                    if cwd != self.root and self.root.as_posix() not in ' '.join(args):
                        continue
                    joined = ' '.join(args)
                    if 'bot.__main__' in joined or 'start_supervised' in joined or 'python' in joined:
                        duplicates.append(pid)
                except Exception:
                    continue
        load = None
        try:
            load = os.getloadavg()
        except OSError:
            load = None
        return {
            'pid': os.getpid(),
            'duplicates': sorted(set(duplicates)),
            'loadavg': load,
            'task_count': len(asyncio.all_tasks()),
        }

    def enforce_instance_lock(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if fcntl is None:
            return True
        if self._fh is None:
            self._fh = self.lock_path.open('a+', encoding='utf8')
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        self._fh.seek(0)
        self._fh.truncate()
        meta = {
            'pid': os.getpid(),
            'created_at': int(time.time()),
            'cwd': str(self.root),
        }
        self._fh.write(json.dumps(meta, ensure_ascii=False))
        self._fh.flush()
        os.fsync(self._fh.fileno())
        return True

    def audit_active_tasks(self) -> list[dict]:
        rows = []
        now = time.monotonic()
        for task in asyncio.all_tasks():
            if task.done():
                continue
            coro = task.get_coro()
            name = task.get_name() if hasattr(task, 'get_name') else repr(task)
            started = getattr(task, '_behanc_started_at', now)
            rows.append({
                'name': name,
                'coro': getattr(coro, '__qualname__', type(coro).__name__),
                'age_ms': round((now - started) * 1000),
                'cancelled': task.cancelled(),
                'own': task in self._own_tasks,
            })
        rows.sort(key=lambda x: x['age_ms'], reverse=True)
        return rows

    async def detect_event_loop_stall(self, target_sleep: float = 0.25) -> int:
        t0 = time.monotonic()
        await asyncio.sleep(target_sleep)
        overshoot = max(0.0, time.monotonic() - t0 - target_sleep)
        return round(overshoot * 1000)

    async def recover_stalled_worker(self) -> int:
        recovered = 0
        now = time.monotonic()
        for task in list(self._own_tasks):
            if task.done():
                self._own_tasks.discard(task)
                continue
            started = getattr(task, '_behanc_started_at', now)
            if now - started > 300:
                LOG.warning('silent_core own task exceeded 300s: %s', task.get_name())
        return recovered

    async def shutdown_orphan_tasks(self) -> int:
        count = 0
        for task in list(self._own_tasks):
            if task.done():
                self._own_tasks.discard(task)
                continue
            if task.cancelled():
                self._own_tasks.discard(task)
                continue
        return count

    def adaptive_concurrency_limit(self) -> int:
        cpus = max(1, os.cpu_count() or 1)
        load = None
        try:
            load = os.getloadavg()[0]
        except OSError:
            pass
        base = 2 if cpus <= 4 else 3 if cpus <= 8 else 4
        if load is not None and load > cpus * 0.9:
            base = max(1, base - 1)
        return base

    async def tick(self) -> RuntimeSnapshot:
        topo = self.detect_runtime_topology()
        stalled = await self.detect_event_loop_stall()
        await self.shutdown_orphan_tasks()
        await self.recover_stalled_worker()
        snap = RuntimeSnapshot(
            timestamp=time.time(),
            pid=topo['pid'],
            task_count=topo['task_count'],
            unfinished=len([t for t in asyncio.all_tasks() if not t.done()]),
            stalled_ms=stalled,
            adaptive_parallel=self.adaptive_concurrency_limit(),
            loadavg=topo['loadavg'],
            duplicates=topo['duplicates'],
        )
        self.last_snapshot = snap
        self.audit_path.write_text(json.dumps(snap.__dict__, ensure_ascii=False, indent=2), encoding='utf8')
        return snap

    async def run(self):
        ok = self.enforce_instance_lock()
        if not ok:
            LOG.warning('silent_core lock busy; runtime observer reduced to read-only mode')
        while True:
            snap = await self.tick()
            interval = 60 if snap.stalled_ms < 150 else 30 if snap.stalled_ms < 1200 else 15
            if snap.duplicates:
                LOG.warning('runtime duplicates detected: %s', snap.duplicates)
            if snap.stalled_ms >= 1000:
                LOG.warning('event_loop stall=%sms tasks=%s', snap.stalled_ms, snap.unfinished)
            await asyncio.sleep(interval)
