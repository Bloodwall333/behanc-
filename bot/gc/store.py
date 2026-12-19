"""Persistent, exactly-once message accounting for Telegram group activity.

v6.26.1 extends v6.26.0 without deleting/migrating existing counts.
Daily aggregates begin with messages OBSERVED after this schema update; no
attempt to infer unavailable historic daily timestamps from old gc_seen rows.
"""
from __future__ import annotations
from ..count_evidence_v62842 import install_schema as evidence_schema42, baseline as evidence_baseline42, append as evidence_append42, retry_record  # MG42_INTEGRITY
import asyncio
from datetime import datetime
from pathlib import Path
import time
from zoneinfo import ZoneInfo
import os
import aiosqlite
from ..sqlite_jobs import job
from ..count_evidence_v62842 import baseline_sync as _baseline_sync, append_sync as _append_sync

SCHEMA = """
CREATE TABLE IF NOT EXISTS gc_seen (
 chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
 PRIMARY KEY(chat_id,message_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS gc_groups (
 chat_id INTEGER PRIMARY KEY, total INTEGER NOT NULL DEFAULT 0 CHECK(total>=0),
 first_at INTEGER NOT NULL, last_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gc_users (
 chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,name TEXT NOT NULL,
 username TEXT,messages INTEGER NOT NULL DEFAULT 0 CHECK(messages>=0),
 first_at INTEGER NOT NULL,last_at INTEGER NOT NULL,
 PRIMARY KEY(chat_id,user_id)
);
CREATE INDEX IF NOT EXISTS gc_user_top ON gc_users(chat_id,messages DESC,user_id ASC);
CREATE INDEX IF NOT EXISTS gc_users_username ON gc_users(chat_id,username COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS gc_activation (
 chat_id INTEGER PRIMARY KEY, started_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gc_daily (
 chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,day TEXT NOT NULL,
 messages INTEGER NOT NULL DEFAULT 0 CHECK(messages>=0),
 PRIMARY KEY(chat_id,user_id,day)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gc_daily_rank ON gc_daily(chat_id,day,messages DESC,user_id ASC);
"""

def group_timezone():
    try:
        return ZoneInfo(os.environ.get('GC_TIMEZONE', 'America/Bahia'))
    except (KeyError, ValueError):
        return ZoneInfo('America/Bahia')

def day_for(timestamp):
    return datetime.fromtimestamp(int(timestamp), tz=group_timezone()).strftime('%Y-%m-%d')


def _record_tx(c,cid,mid,uid,t,day,name,username):
    c.execute('BEGIN IMMEDIATE')
    try:
        _baseline_sync(c,cid)
        c.execute('INSERT OR IGNORE INTO gc_activation VALUES (?,?)',(cid,t))
        if c.execute('INSERT OR IGNORE INTO gc_seen(chat_id,message_id) VALUES (?,?)',(cid,mid)).rowcount==0:
            c.commit()
            return False
        c.execute('''INSERT INTO gc_groups(chat_id,total,first_at,last_at)
            VALUES (?,1,?,?) ON CONFLICT(chat_id) DO UPDATE SET
            total=total+1,first_at=MIN(first_at,excluded.first_at),
            last_at=MAX(last_at,excluded.last_at)''',(cid,t,t))
        c.execute('''INSERT INTO gc_users(chat_id,user_id,name,username,messages,first_at,last_at)
            VALUES (?,?,?,?,1,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET
            name=excluded.name,username=excluded.username,messages=messages+1,
            first_at=MIN(first_at,excluded.first_at),last_at=MAX(last_at,excluded.last_at)''',
            (cid,uid,name,username,t,t))
        c.execute('''INSERT INTO gc_daily(chat_id,user_id,day,messages)
            VALUES (?,?,?,1) ON CONFLICT(chat_id,user_id,day)
            DO UPDATE SET messages=messages+1''',(cid,uid,day))
        _append_sync(c,cid,mid,uid,t,day)
        c.commit()
        return True
    except BaseException:
        c.rollback()
        raise

class GroupCounter:
    def __init__(self,path):
        self.path=Path(path)
        self.conn=None
        self.lock=asyncio.Lock()

    async def open(self):
        async with self.lock:
            if self.conn is not None: return
            self.path.parent.mkdir(parents=True,exist_ok=True)
            c=await aiosqlite.connect(self.path,timeout=3)
            try:
                c.row_factory=aiosqlite.Row
                await c.execute('PRAGMA journal_mode=WAL')
                await c.execute('PRAGMA busy_timeout=2000')
                await c.execute('PRAGMA synchronous=NORMAL')
                await c.executescript(SCHEMA)
                await c.commit()
                await evidence_schema42(c)
            except BaseException:
                await c.close()
                raise
            self.conn=c

    async def close(self):
        async with self.lock:
            if self.conn:
                c,self.conn=self.conn,None
                await c.close()

    async def activate(self,chat_id,timestamp=None):
        t=max(1,int(timestamp or time.time()))
        async with self.lock:
            await self.conn.execute('INSERT OR IGNORE INTO gc_activation(chat_id,started_at) VALUES (?,?)',(int(chat_id),t))
            await self.conn.commit()

    @retry_record
    async def record(self,chat_id,message_id,user_id,name,username=None,timestamp=None):
        cid=int(chat_id); mid=int(message_id); uid=int(user_id)
        t=max(1,int(timestamp or time.time()))
        day=day_for(t)
        async with self.lock:
            if self.conn is None: raise RuntimeError('gc database is not open')
            # One writer-thread job per message (was 13 thread hops); same statements, same transaction.
            return await job(self.conn,_record_tx,cid,mid,uid,t,day,
                             str(name or 'member')[:110],str(username)[:64] if username else None)

    async def audit(self,chat_id):
        """Read-only integrity diagnostics; never reconstruct unseen history."""
        cid=int(chat_id)
        async with self.lock:
            async with self.conn.execute('SELECT COUNT(*) FROM gc_seen WHERE chat_id=?',(cid,)) as cur:
                seen=int((await cur.fetchone())[0])
            async with self.conn.execute('SELECT COALESCE(SUM(messages),0) FROM gc_users WHERE chat_id=?',(cid,)) as cur:
                users=int((await cur.fetchone())[0])
            async with self.conn.execute('SELECT total,first_at FROM gc_groups WHERE chat_id=?',(cid,)) as cur:
                group=await cur.fetchone()
            async with self.conn.execute('SELECT started_at FROM gc_activation WHERE chat_id=?',(cid,)) as cur:
                activation=await cur.fetchone()
        return {'seen':seen,'users_total':users,'group_total':int(group['total']) if group else 0,
                'first_at':int(group['first_at']) if group and group['first_at'] else
                           (int(activation['started_at']) if activation else None)}

    async def reconcile(self,chat_id):
        """Repair only provably consistent underlying counters, never inflate history."""
        cid=int(chat_id)
        async with self.lock:
            await self.conn.execute('BEGIN IMMEDIATE')
            try:
                async with self.conn.execute('SELECT COUNT(*) FROM gc_seen WHERE chat_id=?',(cid,)) as cur:
                    seen=int((await cur.fetchone())[0])
                async with self.conn.execute('SELECT COALESCE(SUM(messages),0),MIN(first_at),MAX(last_at) FROM gc_users WHERE chat_id=?',(cid,)) as cur:
                    users,earliest,latest=await cur.fetchone()
                async with self.conn.execute('SELECT total FROM gc_groups WHERE chat_id=?',(cid,)) as cur:
                    prior=await cur.fetchone()
                if seen and seen==int(users or 0) and (prior is None or int(prior['total'])!=seen):
                    await self.conn.execute('INSERT INTO gc_groups(chat_id,total,first_at,last_at) VALUES (?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET total=excluded.total, first_at=MIN(gc_groups.first_at,excluded.first_at), last_at=MAX(gc_groups.last_at,excluded.last_at)',
                        (cid,seen,int(earliest),int(latest)))
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def snapshot(self,chat_id):
        cid=int(chat_id)
        await self.reconcile(cid)
        async with self.lock:
            async with self.conn.execute('''SELECT g.total,g.first_at,g.last_at,
                a.started_at FROM gc_activation a LEFT JOIN gc_groups g ON g.chat_id=a.chat_id
                WHERE a.chat_id=?''',(cid,)) as cur:
                row=await cur.fetchone()
            if row is None:
                async with self.conn.execute('SELECT total,first_at,last_at FROM gc_groups WHERE chat_id=?',(cid,)) as cur:
                    row=await cur.fetchone()
            async with self.conn.execute('''SELECT user_id,name,username,messages FROM gc_users
                WHERE chat_id=? ORDER BY messages DESC,user_id ASC LIMIT 2''',(cid,)) as cur:
                top=[dict(x) for x in await cur.fetchall()]
        return {'total':int(row['total'] or 0) if row else 0,
                'first_at':min(int(row['first_at']),int(row['started_at'])) if row and 'started_at' in row.keys() and row['first_at'] and row['started_at'] else (int(row['first_at'] or row['started_at']) if row and 'started_at' in row.keys() and (row['first_at'] or row['started_at']) else (int(row['first_at']) if row and row['first_at'] else None)),
                'last_at':int(row['last_at']) if row and row['last_at'] else None,
                'top':top}

    async def user_snapshot(self,chat_id,user_id,*,day=None):
        cid=int(chat_id); uid=int(user_id); day=day or day_for(time.time())
        async with self.lock:
            async with self.conn.execute('SELECT user_id,name,username,messages FROM gc_users WHERE chat_id=? AND user_id=?',(cid,uid)) as cur:
                row=await cur.fetchone()
            if not row:
                return {'user_id':uid,'total':0,'rank':None,'today':0,'today_rank':None,'day':day,'neighbors':(None,None)}
            total=int(row['messages'])
            # Adjacent positions in the *actual* group ranking: exactly one
            # immediately above and one immediately below the queried member.
            # The ordering is identical to the public ranking, including ties.
            async with self.conn.execute('''SELECT user_id,name,username,messages
                FROM gc_users WHERE chat_id=? AND
                (messages>? OR (messages=? AND user_id<?))
                ORDER BY messages ASC,user_id DESC LIMIT 1''',
                (cid,total,total,uid)) as cur:
                above=await cur.fetchone()
            async with self.conn.execute('''SELECT user_id,name,username,messages
                FROM gc_users WHERE chat_id=? AND
                (messages<? OR (messages=? AND user_id>?))
                ORDER BY messages DESC,user_id ASC LIMIT 1''',
                (cid,total,total,uid)) as cur:
                below=await cur.fetchone()
            async with self.conn.execute('''SELECT COUNT(*)+1 FROM gc_users
                WHERE chat_id=? AND (messages>? OR (messages=? AND user_id<?))''',(cid,total,total,uid)) as cur:
                rank=int((await cur.fetchone())[0])
            async with self.conn.execute('SELECT messages FROM gc_daily WHERE chat_id=? AND user_id=? AND day=?',(cid,uid,day)) as cur:
                daily=await cur.fetchone()
            today=int(daily[0]) if daily else 0
            # No false ranking for a participant without recorded messages today.
            today_rank=None
            if today:
                async with self.conn.execute('''SELECT COUNT(*)+1 FROM gc_daily WHERE chat_id=? AND day=?
                    AND (messages>? OR (messages=? AND user_id<?))''',(cid,day,today,today,uid)) as cur:
                    today_rank=int((await cur.fetchone())[0])
        # Do not invent ranking neighbors when there is no preceding/next row.
        neighbors=(dict(above,rank=rank-1) if above is not None else None,
                   dict(below,rank=rank+1) if below is not None else None)
        return {'user_id':uid,'name':row['name'],'username':row['username'],
                'total':total,'rank':rank,'today':today,'today_rank':today_rank,
                'day':day,'neighbors':neighbors}

    async def find_username(self,chat_id,username):
        async with self.lock:
            async with self.conn.execute('SELECT user_id FROM gc_users WHERE chat_id=? AND username=? COLLATE NOCASE ORDER BY last_at DESC LIMIT 1',
                                         (int(chat_id),str(username).lstrip('@'))) as cur:
                row=await cur.fetchone()
        return int(row[0]) if row else None
