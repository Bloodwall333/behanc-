"""Short, explicitly closed SQLite transactions, serialized per file in this process."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import threading
import weakref

_LOCKS = weakref.WeakValueDictionary()
_GUARD = threading.Lock()


def _lock(path):
    key=str(Path(path).resolve())
    with _GUARD:
        lock=_LOCKS.get(key)
        if lock is None:
            lock=threading.RLock()
            _LOCKS[key]=lock
        return lock


@contextmanager
def connection(path, *, timeout=3):
    """Keep the transaction's original commit/rollback semantics and always close.

    Called from worker threads in async handlers. No session database or shared
    aiosqlite connection is changed. No retry of an uncertain commit.
    """
    lock=_lock(path)
    if not lock.acquire(timeout=timeout):
        raise sqlite3.OperationalError('database is locked: local transaction deadline')
    conn=None
    try:
        conn=sqlite3.connect(str(path),timeout=timeout)
        conn.execute('PRAGMA busy_timeout='+str(int(timeout*1000)))
        with conn:
            yield conn
    finally:
        try:
            if conn is not None:
                conn.close()
        finally:
            lock.release()
