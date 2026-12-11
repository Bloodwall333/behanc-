"""BEHANC 6.28.84: bounded, optional cleanup while screen is playing.

This module never touches the active screen folder, media source, databases,
voice worker, credentials, or non-screen directories. It does no Bot API calls.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import stat
import time
from pathlib import Path

LOG = logging.getLogger('media_guard.screen84')
SCREEN_FOLDER = re.compile(r'^screen_[a-zA-Z0-9_]{6,16}$')
MIB = 1024 * 1024
MIN_AGE = 24 * 3600  # Never remove a directory modified in the past 24h.
SCAN_INTERVAL = 15 * 60
CLEAN_THRESHOLD = 768 * MIB
MAX_REMOVE_BYTES = 96 * MIB  # bounded I/O pressure while a call is active


def _eligible(root: Path, candidate: Path, current_folder: Path | None,
              current_media: Path | None, *, now: float) -> bool:
    if not SCREEN_FOLDER.fullmatch(candidate.name) or candidate.is_symlink():
        return False
    if candidate.parent != root or not candidate.is_dir():
        return False
    if current_folder is not None and candidate == current_folder:
        return False
    if current_media is not None and (current_media == candidate or candidate in current_media.parents):
        return False
    try:
        if now - candidate.stat().st_mtime <= MIN_AGE:
            return False
        size = 0
        for folder, dirs, files in os.walk(candidate, followlinks=False):
            parent = Path(folder)
            for name in dirs + files:
                path = parent / name
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                    return False
                if now - info.st_mtime <= MIN_AGE:
                    return False
                if stat.S_ISREG(info.st_mode):
                    size += info.st_size
                    if size > MAX_REMOVE_BYTES:
                        return False
        return True
    except OSError:
        return False


def safe_sweep(data_root: str | Path, current: str | Path | None,
               media: str | Path | None) -> dict:
    """Conservatively remove at most one stale scratch folder, under disk pressure.

    A 24h age bound and 96 MiB maximum make this maintenance best-effort; it is
    intentionally not a solution for an active 3GB download. No external paths.
    """
    root = Path(data_root)
    if root.is_symlink() or not root.is_dir():
        return {'status': 'invalid_root', 'removed_bytes': 0}
    root = root.resolve(strict=True)
    now = time.time()
    remaining = shutil.disk_usage(root).free
    if remaining >= CLEAN_THRESHOLD:
        return {'status': 'space_ok', 'free': remaining, 'removed_bytes': 0}
    current_folder = Path(current).resolve(strict=False) if current else None
    current_media = Path(media).resolve(strict=False) if media else None
    if current_folder and current_folder.parent != root:
        return {'status': 'invalid_active_folder', 'removed_bytes': 0}
    for candidate in sorted(root.iterdir(), key=lambda p: p.name):
        if not _eligible(root, candidate, current_folder, current_media, now=now):
            continue
        old_free = shutil.disk_usage(root).free
        try:
            shutil.rmtree(candidate)
        except OSError as exc:
            LOG.warning('SCREEN84 cleanup skipped (%s)', type(exc).__name__)
            return {'status': 'cleanup_failed', 'removed_bytes': 0}
        new_free = shutil.disk_usage(root).free
        return {'status': 'stale_removed', 'removed_bytes': max(0, new_free - old_free), 'free': new_free}
    return {'status': 'no_safe_candidates', 'free': remaining, 'removed_bytes': 0}


class LiveMaintenance:
    def __init__(self):
        self._last_run = time.monotonic()
        self._task: asyncio.Task | None = None

    def schedule_if_due(self, data_root, current_folder, current_media) -> None:
        # BEHANC_CONSOLIDATED_1_LIVE: no disk sweep while screen audio is active.
        return None

    @staticmethod
    def _done(task: asyncio.Task) -> None:
        try:
            result = task.result()
            if result.get('status') == 'stale_removed':
                LOG.info('SCREEN84 | safe scratch cleanup | recovered_bytes=%d', result['removed_bytes'])
            elif result.get('status') not in ('space_ok', 'no_safe_candidates'):
                LOG.info('SCREEN84 | cleanup status=%s', result.get('status'))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            LOG.warning('SCREEN84 | cleaner failed safely | type=%s', type(exc).__name__)
