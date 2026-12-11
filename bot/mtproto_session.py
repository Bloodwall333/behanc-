"""Reusable MTProto bot sessions for large uploads and private MP4 downloads.

Before: every large upload/download built a throwaway in-memory client, so each
one paid a fresh auth-key exchange plus a bot login (seconds on a tablet, and
repeated logins count against Telegram's limits).

Now the auth key is kept in DATA_DIR/mtproto/<tag>_<token-hash>.session and
reused. The token hash in the name means a new BOT_TOKEN never reuses an old
login. If the file is busy (two transfers at once) or unusable, the call falls
back to the old in-memory behaviour, so nothing that worked before can break.
"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import sqlite3

LOG = logging.getLogger('behanc.mtproto_session')

_locks: dict[int, object] = {}


def _workdir() -> Path:
    from .config import ROOT
    base = Path(os.environ.get('DATA_DIR') or (ROOT / 'data')).expanduser()
    if not base.is_absolute():
        base = ROOT / base
    folder = base / 'mtproto'
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def _usable(path: Path) -> bool:
    if not path.exists():
        return True
    try:
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1) as con:
            return con.execute('PRAGMA quick_check(1)').fetchone() == ('ok',)
    except sqlite3.Error:
        return False


def make_bot_client(tag: str, api_id, api_hash: str, bot_token: str, **options):
    from pyrogram import Client
    options.setdefault('no_updates', True)
    if os.environ.get('BEHANC_MTPROTO_PERSIST', '1').strip().lower() in ('0', 'off', 'false', 'no'):
        return Client(tag + '_ephemeral', api_id=int(api_id), api_hash=api_hash,
                      bot_token=bot_token, in_memory=True, **options)
    try:
        folder = _workdir()
        name = f"{tag}_{hashlib.sha256(bot_token.encode()).hexdigest()[:16]}"
        session = folder / (name + '.session')
        if not _usable(session):
            LOG.warning('MTProto session %s unusable; starting a new one', tag)
            session.unlink(missing_ok=True)
        handle = open(folder / (name + '.lock'), 'a')
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise
        client = Client(name, api_id=int(api_id), api_hash=api_hash, bot_token=bot_token,
                        workdir=str(folder), in_memory=False, **options)
        _locks[id(client)] = handle
        return client
    except (BlockingIOError, OSError) as exc:
        LOG.info('MTProto %s using in-memory session (%s)', tag, type(exc).__name__)
        return Client(tag + '_ephemeral', api_id=int(api_id), api_hash=api_hash,
                      bot_token=bot_token, in_memory=True, **options)


async def stop(client, timeout: float) -> None:
    """Stop the client (saves the session) and release its file lock."""
    try:
        await asyncio.wait_for(client.stop(), timeout=timeout)
    finally:
        handle = _locks.pop(id(client), None)
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass


def discard(client) -> None:
    """After a failed start, drop the saved session so the next try logs in fresh."""
    handle = _locks.pop(id(client), None)
    name = getattr(client, 'name', None)
    workdir = getattr(client, 'workdir', None)
    if handle is not None and name and workdir:
        try:
            (Path(workdir) / (name + '.session')).unlink(missing_ok=True)
        except OSError:
            pass
    if handle is not None:
        try:
            handle.close()
        except OSError:
            pass
