"""Boot purge: wipe Behanc's own leftovers so every start is light.

Runs once at startup, before any media job exists (the bot holds bot.lock and
the voice worker has not started), so nothing here can be in use. Only fixed,
bot-generated names are touched. Databases, sessions, .env and user state stay.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

# Per-job staging folders inside DATA_DIR.
_DATA_PREFIXES = ('music_', 'screen_', 'link_delivery_', 'large_download_', 'mg-', 'job_', 'mg105_')
_DATA_FIXED = ('str29_tmp', 'auto_transcribe_tmp', 'temporary_video', '.mg61_prefetch',
               '.mg_music_audio_cache_62828', 'voice_runtime/session_leases')
_KEEP = {'screen_dashboard'}
# Scratch files the bot leaves in $TMPDIR.
_TMP_PREFIXES = ('behanc_find_', 'bot_edits_', 'mg_editorial_worker_', 'mg_fig_', 'at594_')
# Logs that grow without rotation.
_LOG_DROP = ('diagnostics_v62772', 'LogsBerrank', 'perf_core_v62763.json', 'botapi_v62782.json')
_LOG_TRIM = ('launcher.log', 'terminal.log')
_TRIM_BYTES = 512 * 1024


def _size(path: Path) -> int:
    try:
        if path.is_symlink() or path.is_file():
            return path.lstat().st_size
        return sum(p.lstat().st_size for p in path.rglob('*') if not p.is_symlink() and p.is_file())
    except OSError:
        return 0


def _remove(path: Path) -> int:
    freed = _size(path)
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            return 0
    except OSError:
        return 0
    return freed


def _trim(path: Path) -> int:
    """Keep only the tail of an append-only log."""
    try:
        size = path.stat().st_size
        if size <= _TRIM_BYTES:
            return 0
        with path.open('rb') as fh:
            fh.seek(-_TRIM_BYTES, os.SEEK_END)
            tail = fh.read()
        path.write_bytes(tail[tail.find(b'\n') + 1:])
        return size - path.stat().st_size
    except OSError:
        return 0


def purge(data_dir, log_dir=None, tmp_dir=None) -> dict:
    data = Path(data_dir)
    targets = []
    if data.is_dir():
        # Staging is always a mkdtemp folder; files like music_pin.json are state.
        targets += [p for p in data.iterdir() if p.name.startswith(_DATA_PREFIXES)
                    and p.is_dir() and not p.is_symlink() and p.name not in _KEEP]
        targets += [data / name for name in _DATA_FIXED]
        targets += list((data / 'voice_runtime').glob('restarts_*.json'))
    tmp = Path(tmp_dir or tempfile.gettempdir())
    if tmp.is_dir():
        targets += [p for p in tmp.iterdir() if p.name.startswith(_TMP_PREFIXES)]
    locks = Path.home() / '.cache' / 'media_guard_sessions'
    if locks.is_dir():
        targets += list(locks.glob('*.lock'))
    if log_dir is not None and Path(log_dir).is_dir():
        for name in _LOG_DROP:
            path = Path(log_dir) / name
            # Folders stay (writers may already hold them); only their contents go.
            targets += list(path.iterdir()) if path.is_dir() and not path.is_symlink() else [path]
    deleted = freed = 0
    for path in targets:
        if path.exists() or path.is_symlink():
            got = _remove(path)
            deleted += 1
            freed += got
    if log_dir is not None:
        for name in _LOG_TRIM:
            freed += _trim(Path(log_dir) / name)
    return {'deleted': deleted, 'bytes_freed': freed}


def clean_orphaned_media(data_dir, *, older_than=21600, now=None):
    # Public API kept for the maintenance sweep; deletion happens once, at boot.
    return {'deleted': 0, 'bytes_freed': 0}


def _stale(path: Path, cutoff: float) -> bool:
    """True when the entry and everything inside it is older than cutoff (nothing in use)."""
    try:
        if path.is_symlink() or path.lstat().st_mtime > cutoff:
            return False
        if path.is_dir():
            return all(p.lstat().st_mtime <= cutoff for p in path.rglob('*'))
        return True
    except OSError:
        return False


def sweep(data_dir, log_dir=None, tmp_dir=None, *, busy=False, max_age=3600, now=None) -> dict:
    """While running: the boot purge's own targets, but only what is older than max_age.

    busy (music/screen/conversion running) skips the media staging folders entirely.
    """
    import time
    now = time.time() if now is None else now
    cutoff = now - max_age
    data = Path(data_dir)
    targets = []
    if data.is_dir():
        if not busy:
            targets += [p for p in data.iterdir() if p.name.startswith(_DATA_PREFIXES)
                        and p.is_dir() and p.name not in _KEEP]
        for name in ('str29_tmp', 'auto_transcribe_tmp', 'temporary_video'):
            folder = data / name
            if folder.is_dir() and not folder.is_symlink() and not busy:
                targets += list(folder.iterdir())
    tmp = Path(tmp_dir or tempfile.gettempdir())
    if tmp.is_dir():
        targets += [p for p in tmp.iterdir() if p.name.startswith(_TMP_PREFIXES)]
    deleted = freed = 0
    for path in targets:
        if _stale(path, cutoff):
            got = _remove(path)
            deleted += bool(got) or not path.exists()
            freed += got
    # Avatar disk cache: old copies stand in when Telegram is unreachable; 30 days, 1500 files (~45 MB).
    avatars = data / 'cache' / 'avatars'
    if avatars.is_dir() and not avatars.is_symlink():
        files = sorted((p for p in avatars.iterdir() if p.is_file() and not p.is_symlink()),
                       key=lambda p: p.stat().st_mtime)
        for i, p in enumerate(files):
            if p.stat().st_mtime < now - 30 * 86400 or i < len(files) - 1500:
                freed += _remove(p)
                deleted += 1
    if log_dir is not None:
        for name in _LOG_TRIM:
            freed += _trim(Path(log_dir) / name)
    return {'deleted': deleted, 'bytes_freed': freed}
