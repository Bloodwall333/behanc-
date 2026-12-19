"""Dedicated SQLite. Never opens or updates GC, XP, MSG or legacy bot DBs."""
from __future__ import annotations
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import time

DEFAULTS = dict(mode='on', ads=True, flood=True, repeats=True, bots=True,
                events=False, links=False, short=False, mentions=False,
                forwards=False, markup=False, contacts=False, locations=False,
                commands=False, tags=False, risk='review', flood_n=8,
                flood_s=10, pace=10, keep=200, age=86400, hourly=120,
                vault=0, notify_id=0, notify_name='', auto_mute=False,
                notice='off')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS settings(chat INTEGER PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rules(chat INTEGER, kind TEXT, value TEXT,
 PRIMARY KEY(chat,kind,value));
CREATE TABLE IF NOT EXISTS messages(chat INTEGER, mid INTEGER, ts REAL, uid INTEGER,
 username TEXT DEFAULT '', pinned INTEGER, service INTEGER, bot INTEGER,
 digest TEXT, risk TEXT DEFAULT '', gone INTEGER DEFAULT 0,
 PRIMARY KEY(chat,mid));
CREATE INDEX IF NOT EXISTS messages_order ON messages(chat,gone,ts,mid);
CREATE TABLE IF NOT EXISTS cases(id INTEGER PRIMARY KEY AUTOINCREMENT,
 chat INTEGER, mid INTEGER, uid INTEGER, ts REAL, updated REAL, expires REAL,
 reason TEXT, action TEXT, state TEXT, content TEXT DEFAULT '',
 digest TEXT, original TEXT DEFAULT '', vault_chat INTEGER DEFAULT 0,
 vault_mid INTEGER DEFAULT 0, vault_url TEXT DEFAULT '',
 reported INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0, due REAL DEFAULT 0,
 error TEXT DEFAULT '', source TEXT DEFAULT 'live', revision TEXT, UNIQUE(chat,mid,revision));
CREATE INDEX IF NOT EXISTS cases_due ON cases(state,due);
CREATE TABLE IF NOT EXISTS scans(chat INTEGER PRIMARY KEY, state TEXT,
 cursor INTEGER DEFAULT 0, pages INTEGER DEFAULT 0, seen INTEGER DEFAULT 0,
 due REAL DEFAULT 0, error TEXT DEFAULT '', started REAL);
CREATE TABLE IF NOT EXISTS sweeps(chat INTEGER PRIMARY KEY, state TEXT,
 mode TEXT, cursor_ts REAL DEFAULT 0, cursor_mid INTEGER DEFAULT 0,
 deleted INTEGER DEFAULT 0, missing INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
 due REAL DEFAULT 0, error TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS plans(chat INTEGER PRIMARY KEY, token TEXT,
 uid INTEGER, mode TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS removals(chat INTEGER, mid INTEGER, at REAL,
 PRIMARY KEY(chat,mid));
CREATE TABLE IF NOT EXISTS restrictions(chat INTEGER, uid INTEGER,
 permissions TEXT, until REAL, signature TEXT, state TEXT,
 PRIMARY KEY(chat,uid));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS notices52(case_id INTEGER PRIMARY KEY,
 state TEXT NOT NULL, mid INTEGER DEFAULT 0, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS cases_reports52 ON cases(chat,reported,id);
CREATE INDEX IF NOT EXISTS cases_expiry52 ON cases(expires);
CREATE INDEX IF NOT EXISTS removals_time52 ON removals(chat,at);
'''


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = asyncio.Lock()
        self.db = None

    async def open(self):
        async with self.lock:
            await self._thread(self._open)
        # Uncertain destructive operations are never replayed on restart.
        await self.execute("UPDATE cases SET state='uncertain',error='Restart during deletion' WHERE state='deleting'")
        await self.execute("UPDATE cases SET error='Evidence delivery uncertain' WHERE vault_mid=-1")

    async def _thread(self, function):
        # Cancellation of to_thread does not stop sqlite. Keep the outer lock
        # until the thread finishes, even on shutdown/cancellation, so another
        # coroutine cannot concurrently commit or close this connection.
        # One dedicated writer thread for this database (not the shared pool renders use).
        if getattr(self, '_executor', None) is None:
            from concurrent.futures import ThreadPoolExecutor
            self._executor = ThreadPoolExecutor(1, thread_name_prefix='sentinel-db')
        task = asyncio.ensure_future(asyncio.get_running_loop().run_in_executor(self._executor, function))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:await asyncio.shield(task)
                except asyncio.CancelledError:continue
            # Consume any thread exception without releasing the lock early.
            # Cancellation remains the caller's shutdown signal.
            if not task.cancelled():task.exception()
            raise

    def _open(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise RuntimeError('Sentinel database cannot be a symbolic link.')
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        os.chmod(self.path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=NORMAL')  # no fsync per observed message
        self.db.execute('PRAGMA busy_timeout=1000')
        self.db.execute('PRAGMA secure_delete=ON')
        self.db.executescript(SCHEMA)
        self.db.commit()

    async def query(self, sql, args=(), one=False):
        async with self.lock:
            def run():
                rows = self.db.execute(sql, args).fetchall()
                return [dict(row) for row in rows]
            rows = await self._thread(run)
            return (rows[0] if rows else None) if one else rows

    async def execute(self, sql, args=()):
        async with self.lock:
            def run():
                cur = self.db.execute(sql, args)
                self.db.commit()
                return cur.lastrowid
            return await self._thread(run)

    async def claim_case(self, ident, now):
        async with self.lock:
            def run():
                cur=self.db.execute("""UPDATE cases SET state='deleting',updated=?
                  WHERE id=? AND state='queued' AND EXISTS
                  (SELECT 1 FROM messages WHERE messages.chat=cases.chat
                   AND messages.mid=cases.mid AND messages.digest=cases.digest
                   AND messages.pinned=0)""",(now,ident))
                self.db.commit()
                return cur.rowcount==1
            return await self._thread(run)

    async def reserve_notices(self, chat, now):
        async with self.lock:
            def run():
                try:
                    self.db.execute('BEGIN IMMEDIATE')
                    # Previously reserved/confirmed/uncertain cases cannot be
                    # reintroduced by a late evidence upload or an old flag.
                    self.db.execute('UPDATE cases SET reported=2 WHERE chat=? AND reported=0 AND id IN (SELECT case_id FROM notices52)', (chat,))
                    rows = self.db.execute("SELECT * FROM cases WHERE chat=? AND reported=0 AND state NOT IN ('queued','deleting','superseded','allowed') ORDER BY id LIMIT 12", (chat,)).fetchall()
                    for row in rows:
                        self.db.execute('INSERT INTO notices52(case_id,state,at) VALUES (?,\'reserved\',?)', (row['id'], now))
                        self.db.execute('UPDATE cases SET reported=-1 WHERE id=?', (row['id'],))
                    self.db.commit()
                    return [dict(row) for row in rows]
                except BaseException:
                    self.db.rollback()
                    raise
            return await self._thread(run)

    async def finish_notices(self, ids, state, mid=0):
        async with self.lock:
            def run():
                try:
                    self.db.execute('BEGIN IMMEDIATE')
                    for ident in ids:
                        if state == 'rejected':
                            self.db.execute('DELETE FROM notices52 WHERE case_id=? AND state=\'reserved\'', (ident,))
                            self.db.execute('UPDATE cases SET reported=0 WHERE id=?', (ident,))
                        else:
                            self.db.execute('UPDATE notices52 SET state=?,mid=? WHERE case_id=?', (state,mid,ident))
                            self.db.execute('UPDATE cases SET reported=? WHERE id=?', (1 if state=='confirmed' else -1,ident))
                    self.db.commit()
                except BaseException:
                    self.db.rollback()
                    raise
            await self._thread(run)

    async def cfg(self, chat):
        row = await self.query('SELECT value FROM settings WHERE chat=?', (chat,), one=True)
        return dict(DEFAULTS, **(json.loads(row['value']) if row else {}))

    async def configure(self, chat, **patch):
        cfg = await self.cfg(chat)
        cfg.update(patch)
        await self.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',
                           (chat, json.dumps(cfg, ensure_ascii=True)))
        return cfg

    async def rules(self, chat):
        return await self.query('SELECT kind,value FROM rules WHERE chat=? ORDER BY kind,value', (chat,))

    async def record(self, chat, item):
        await self.execute('''INSERT INTO messages(chat,mid,ts,uid,username,pinned,service,bot,digest,risk)
          VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat,mid) DO UPDATE SET
          pinned=excluded.pinned,service=excluded.service,digest=excluded.digest,risk=excluded.risk''',
          (chat,item['mid'],item['ts'],item['uid'],item.get('username',''),
           bool(item.get('pinned')),bool(item.get('service')),bool(item.get('bot')),
           item.get('digest',''),item.get('risk','')))

    async def observe_write(self, chat, item, pinned_mid=None):
        """record() + pinned flag + supersede stale decisions: one job, one commit."""
        async with self.lock:
            def run():
                db = self.db
                db.execute('''INSERT INTO messages(chat,mid,ts,uid,username,pinned,service,bot,digest,risk)
                  VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat,mid) DO UPDATE SET
                  pinned=excluded.pinned,service=excluded.service,digest=excluded.digest,risk=excluded.risk''',
                  (chat,item['mid'],item['ts'],item['uid'],item.get('username',''),
                   bool(item.get('pinned')),bool(item.get('service')),bool(item.get('bot')),
                   item.get('digest',''),item.get('risk','')))
                if pinned_mid is not None:
                    db.execute('UPDATE messages SET pinned=1 WHERE chat=? AND mid=?',(chat,pinned_mid))
                db.execute("UPDATE cases SET state='superseded' WHERE chat=? AND mid=? AND digest<>? AND state IN ('queued','review','held')",
                           (chat,item['mid'],item['digest']))
                db.commit()
            return await self._thread(run)

    async def case(self, chat, item, verdict, original='', *, queue=True, source='live'):
        now = time.time()
        await self.execute('''INSERT OR IGNORE INTO cases
          (chat,mid,uid,ts,updated,expires,reason,action,state,content,digest,original,source,revision)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
          (chat,item['mid'],item['uid'],item['ts'],now,now+86400,
           verdict.reason,verdict.action,'queued' if verdict.action=='delete' and queue else 'review',
           item.get('text','')[:3000],item['digest'],original,source,item['digest']))
        row=await self.query('SELECT * FROM cases WHERE chat=? AND mid=? AND revision=?',
                              (chat,item['mid'],item['digest']),one=True)
        if queue and row['state']=='superseded':
            await self.execute('UPDATE cases SET state=?,updated=?,reported=0 WHERE id=?',
                ('queued' if verdict.action=='delete' else 'review',now,row['id']))
            row['state']='queued' if verdict.action=='delete' else 'review'
        return row

    async def gone(self, chat, mid):
        await self.execute('UPDATE messages SET gone=1 WHERE chat=? AND mid=?',(chat,mid))

    async def close(self):
        async with self.lock:
            if self.db is not None:
                def run():
                    self.db.execute('PRAGMA wal_checkpoint(PASSIVE)')
                    self.db.close()
                    self.db = None
                await self._thread(run)
            if getattr(self, '_executor', None) is not None:
                self._executor.shutdown(wait=False)
                self._executor = None
