"""Run a whole multi-statement SQLite transaction as ONE job on aiosqlite's own
writer thread (one thread per database, already queue-fed by aiosqlite).

Each `await conn.execute(...)` is a thread hop: a queue put, a self-pipe wake of
the event loop and a callback. Under PRoot every one of those is a traced
syscall, so a 12-statement transaction cost 12+ loop wake-ups per message.
`job(conn, fn, ...)` costs one.
"""
from __future__ import annotations


async def job(conn, fn, *args):
    """fn(sqlite3.Connection, *args) runs on `conn`'s thread; its result is returned."""
    raw = conn._conn  # aiosqlite >= 0.17: the sqlite3.Connection owned by that thread
    return await conn._execute(fn, raw, *args)


def tune(raw):
    """WAL + synchronous=NORMAL: no fsync per commit (durable across app crashes)."""
    raw.execute('PRAGMA journal_mode=WAL')
    raw.execute('PRAGMA synchronous=NORMAL')
