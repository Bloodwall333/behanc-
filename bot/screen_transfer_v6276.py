"""Screen downloader health: detect real file progress without touching video settings.

No external I/O and no logging of source URLs. Byte counters are advisory:
filesystem changes reset idle budgets but never fake a completed transfer.
"""
from __future__ import annotations
import asyncio
import os
import time
from pathlib import Path


def _clamped_env(key: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(os.getenv(key, str(default)))
    except (ValueError, TypeError):
        return default
    return max(lo, min(hi, value))


def screen_idle_seconds() -> int:
    return _clamped_env('SCREEN_SOURCE_IDLE_SECONDS', 180, 90, 480)


def max_fragments() -> int:
    return _clamped_env('SCREEN_YTDLP_FRAGMENTS', 4, 1, 6)


def retryable_screen_failure(exc: BaseException) -> bool:
    """Only safe, pre-publication source errors permit one bounded restart."""
    message = str(exc).casefold()
    if any(denied in message for denied in (
        '403', '401', '404', 'forbidden', 'restricted', 'private',
        'not supported', 'file-size', 'configured size limit',
        'configured duration', 'unsafe', 'invalid', 'authorization')):
        return False
    return any(marker in message for marker in (
        'source inactivity', 'read timeout', 'connection reset',
        'request timed out', 'connection timed out', 'connection lost',
        'temporarily unavailable', 'http error 502', 'http error 503',
        'download failed or this site is unsupported. request timed out'))


def _sample_directory(path: Path, max_files=180) -> tuple[tuple[str, int, int], ...]:
    """Read small local metadata only; reject symlinks and avoid recursion storms."""
    data: list[tuple[str, int, int]] = []
    roots = [path]
    while roots and len(data) < max_files:
        base = roots.pop()
        try:
            with os.scandir(base) as entries:
                for item in entries:
                    if item.is_symlink():
                        continue
                    if item.is_dir(follow_symlinks=False):
                        if len(roots) < 24: roots.append(Path(item.path))
                    elif item.is_file(follow_symlinks=False) and not item.name.endswith(('.ytdl','.json','.txt','.log')):
                        stat = item.stat(follow_symlinks=False)
                        data.append((item.path, stat.st_size, stat.st_mtime_ns))
                        if len(data) >= max_files:
                            break
        except (OSError, PermissionError):
            continue
    return tuple(sorted(data))


class TransferPulse:
    """Check local progress at most once every 7s; throttled + off event loop."""
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.last_probe = 0.0
        self.prior: tuple[tuple[str, int, int], ...] = ()
        self._lock = asyncio.Lock()

    async def advanced(self, *, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if now - self.last_probe < 7:
            return False
        async with self._lock:
            if now - self.last_probe < 7:
                return False
            self.last_probe = now
            snapshot = await asyncio.to_thread(_sample_directory, self.folder)
            previous = {p: n for p, n, _ in self.prior}
            # File growth is real progress. Mtime-only metadata changes do not qualify.
            moved = any(size > previous.get(p, 0) for p, size, _ in snapshot)
            self.prior = snapshot
            return moved
