"""SQLite persistence. All database I/O is sent to a thread; no network or Telegram here."""
from __future__ import annotations
import asyncio
from pathlib import Path
from contextlib import contextmanager
import sqlite3
import time


def _db(path):
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=15000')
    return conn


@contextmanager
def _session(path):
    conn = _db(path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


class Store:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'behanc_media_retention50.sqlite3'
        self.root = self.path.parent.parent
        self._lock = asyncio.Lock()

    async def call(self, operation, *args):
        async with self._lock:
            return await asyncio.to_thread(self._call, operation, *args)

    def _call(self, operation, *args):
        if operation == 'init':
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with _session(self.path) as conn:
            if operation == 'init':
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('''CREATE TABLE IF NOT EXISTS settings (
                    chat INTEGER PRIMARY KEY, enabled INTEGER NOT NULL,
                    delay_seconds INTEGER NOT NULL, updated_at INTEGER NOT NULL)''')
                conn.execute('''CREATE TABLE IF NOT EXISTS jobs (
                    chat INTEGER NOT NULL, mid INTEGER NOT NULL, media_type TEXT NOT NULL,
                    due REAL NOT NULL, next_attempt REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, last_error TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    PRIMARY KEY(chat,mid))''')
                conn.execute('CREATE INDEX IF NOT EXISTS idx_media50_due ON jobs(status,next_attempt)')
                conn.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY,value TEXT NOT NULL)')
                if not conn.execute("SELECT 1 FROM meta WHERE key='legacy_import_v1'").fetchone():
                    self._migrate(conn)
                    conn.execute("INSERT INTO meta VALUES ('legacy_import_v1','1')")
                if not conn.execute("SELECT 1 FROM meta WHERE key='age_retry_v2'").fetchone():
                    # Older builds gave up on late jobs without asking Telegram: ask once.
                    conn.execute("""UPDATE jobs SET status='pending',next_attempt=0,attempts=0
                        WHERE status='failed' AND last_error='telegram_age_limit' """)
                    conn.execute("INSERT INTO meta VALUES ('age_retry_v2','1')")
                conn.execute("DELETE FROM jobs WHERE status='failed' AND created_at<?", (time.time() - 7 * 86400,))
                return None
            if operation == 'config':
                row=conn.execute('SELECT enabled,delay_seconds FROM settings WHERE chat=?',args).fetchone()
                return dict(row) if row else None
            if operation == 'set':
                chat,enabled,delay=args
                conn.execute('''INSERT INTO settings VALUES (?,?,?,?) ON CONFLICT(chat)
                    DO UPDATE SET enabled=excluded.enabled,delay_seconds=excluded.delay_seconds,updated_at=excluded.updated_at''',
                    (chat,int(enabled),int(delay),int(time.time())))
                if enabled:
                    # The new timer also applies to media already waiting.
                    conn.execute("""UPDATE jobs SET due=created_at+?,next_attempt=created_at+?
                        WHERE chat=? AND status='pending' """,(int(delay),int(delay),chat))
                return None
            if operation == 'enqueue':
                chat,mid,kind,due,stamp=args
                conn.execute('''INSERT OR IGNORE INTO jobs(chat,mid,media_type,due,next_attempt,created_at)
                    VALUES(?,?,?,?,?,?)''',(chat,mid,kind,due,due,stamp))
                return None
            if operation == 'pin':
                conn.execute('DELETE FROM jobs WHERE chat=? AND mid=?',args)
                return None
            if operation == 'due':
                now,limit=args
                return [dict(row) for row in conn.execute('''SELECT chat,mid,media_type,due,attempts,created_at
                    FROM jobs WHERE status='pending' AND next_attempt<=? ORDER BY next_attempt ASC LIMIT ?''',(now,limit))]
            if operation == 'complete':
                chat,mids=args
                conn.executemany('DELETE FROM jobs WHERE chat=? AND mid=?',[(chat,mid) for mid in mids])
                return None
            if operation == 'park':
                # Everything due in this chat waits for the same reason.
                chat,until,reason=args
                conn.execute("""UPDATE jobs SET next_attempt=?,last_error=?
                    WHERE chat=? AND status='pending' AND next_attempt<=?""",(until,reason[:120],chat,time.time()))
                return None
            if operation == 'release':
                conn.execute("""UPDATE jobs SET next_attempt=0,last_error=''
                    WHERE chat=? AND status='pending' AND last_error='no_delete_right' """,args)
                return None
            if operation == 'retry':
                chat,mid,attempts,next_try,error=args
                conn.execute('''UPDATE jobs SET attempts=?,next_attempt=?,last_error=?
                    WHERE chat=? AND mid=? AND status='pending' ''',(attempts,next_try,error[:120],chat,mid))
                return None
            if operation == 'fail':
                chat,mid,reason=args
                conn.execute("UPDATE jobs SET status='failed',last_error=? WHERE chat=? AND mid=?",(reason[:120],chat,mid))
                return None
            if operation == 'stats':
                chat,=args
                pending=conn.execute("SELECT COUNT(*) FROM jobs WHERE chat=? AND status='pending'",(chat,)).fetchone()[0]
                late=conn.execute("SELECT COUNT(*) FROM jobs WHERE chat=? AND status='pending' AND due<?",
                                  (chat,time.time()-60)).fetchone()[0]
                failed=dict(conn.execute("""SELECT last_error,COUNT(*) FROM jobs WHERE chat=? AND status='failed'
                    GROUP BY last_error""",(chat,)).fetchall())
                return dict(pending=pending,late=late,failed=failed)
        raise ValueError('Unknown store operation')

    def _migrate(self, conn):
        # One-way, additive copy. Never touch/drop legacy databases, old pending jobs,
        # or configurations; prioritize any settings already created in this database.
        candidates = (self.root / 'media_autodelete.db', self.path.parent / 'media_autodelete.db')
        for legacy in candidates:
            if not legacy.is_file() or legacy.is_symlink() or legacy.resolve()==self.path.resolve():
                continue
            try:
                with _session(legacy) as old:
                    names = {r[0] for r in old.execute('SELECT name FROM sqlite_master WHERE type="table"')}
                    if not {'groups','pending_deletions'} <= names:
                        continue
                    for row in old.execute('SELECT chat_id,enabled,delay_seconds,updated_at FROM groups'):
                        if int(row['delay_seconds']) < 1 or int(row['delay_seconds']) >= 172800:continue
                        conn.execute('INSERT OR IGNORE INTO settings VALUES (?,?,?,?)',tuple(row))
                    for row in old.execute('SELECT chat_id,message_id,delete_at,media_type,created_at FROM pending_deletions'):
                        conn.execute('''INSERT OR IGNORE INTO jobs(chat,mid,media_type,due,next_attempt,created_at)
                            VALUES(?,?,?,?,?,?)''',(int(row['chat_id']),int(row['message_id']),str(row['media_type']),
                            float(row['delete_at']),float(row['delete_at']),float(row['created_at'])))
            except (sqlite3.Error, OSError, ValueError, TypeError):
                # Corrupt or incompatible legacy DB cannot block safe new DB startup.
                continue
