"""Content-free accounting evidence. Existing aggregates are never reset.

Call install_schema while GC is locked, before record starts. append() belongs
to the SAME transaction as gc_seen and every aggregate. Audit is read-only.
The opening baseline is historical state, not independently verified history.
"""
from __future__ import annotations
import time
import asyncio
import functools
import sqlite3
from .incident_core_v62842 import GROUP

def retry_record(fn):
    """Retry only rolled-back SQLite BUSY/LOCKED transactions, at most twice.
    gc_seen's primary key makes a repeated observation idempotent.
    """
    @functools.wraps(fn)
    async def call(*args,**kwargs):
        for attempt in range(3):
            try:return await fn(*args,**kwargs)
            except sqlite3.OperationalError as exc:
                code=getattr(exc,'sqlite_errorcode',0)&255
                if code not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED) or attempt==2:raise
                await asyncio.sleep((.08,.24)[attempt])
    return call

DDL = '''
CREATE TABLE IF NOT EXISTS gc42_baseline (
 chat_id INTEGER NOT NULL, kind TEXT NOT NULL, user_id INTEGER NOT NULL,
 day TEXT NOT NULL, value INTEGER NOT NULL CHECK(value>=0),
 PRIMARY KEY(chat_id,kind,user_id,day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS gc42_events (
 chat_id INTEGER NOT NULL,message_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
 observed_at INTEGER NOT NULL,message_at INTEGER NOT NULL,day TEXT NOT NULL,
 PRIMARY KEY(chat_id,message_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gc42_user_day ON gc42_events(chat_id,user_id,day);
'''

async def install_schema(conn):
    await conn.executescript(DDL)
    await conn.execute('BEGIN IMMEDIATE')
    try:
        # Marker written last, atomically with the entire per-chat baseline.
        async with conn.execute('SELECT chat_id FROM gc_groups UNION SELECT chat_id FROM gc_users UNION SELECT chat_id FROM gc_daily UNION SELECT chat_id FROM gc_seen') as c:
            chats = {int(r[0]) for r in await c.fetchall()}
        if GROUP>=0:raise RuntimeError('Active GC group is not configured')
        chats.add(GROUP)
        for cid in sorted(chats):
            await baseline(conn,cid)
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise

async def baseline(conn,cid):
    async with conn.execute("SELECT 1 FROM gc42_baseline WHERE chat_id=? AND kind='marker'",(cid,)) as cur:
        if await cur.fetchone(): return
    async with conn.execute('SELECT COALESCE(SUM(messages),0) FROM gc_users WHERE chat_id=?',(cid,)) as c:
        users=int((await c.fetchone())[0])
    async with conn.execute('SELECT COALESCE(MAX(total),0) FROM gc_groups WHERE chat_id=?',(cid,)) as c:
        group=int((await c.fetchone())[0])
    async with conn.execute('SELECT COUNT(*) FROM gc_seen WHERE chat_id=?',(cid,)) as c:
        seen=int((await c.fetchone())[0])
    await conn.executemany('INSERT INTO gc42_baseline VALUES(?,?,?,?,?)',
        [(cid,'users_total',0,'',users),(cid,'group',0,'',group),(cid,'seen',0,'',seen)])
    await conn.execute("INSERT INTO gc42_baseline SELECT chat_id,'user',user_id,'',messages FROM gc_users WHERE chat_id=?",(cid,))
    await conn.execute("INSERT INTO gc42_baseline SELECT chat_id,'daily',user_id,day,messages FROM gc_daily WHERE chat_id=?",(cid,))
    await conn.execute("INSERT INTO gc42_baseline VALUES(?,'marker',0,'',?)",(cid,int(time.time())))

def baseline_sync(c,cid):
    """Same as baseline(), for a sqlite3 connection inside one writer-thread job."""
    if c.execute("SELECT 1 FROM gc42_baseline WHERE chat_id=? AND kind='marker'",(cid,)).fetchone(): return
    users=int(c.execute('SELECT COALESCE(SUM(messages),0) FROM gc_users WHERE chat_id=?',(cid,)).fetchone()[0])
    group=int(c.execute('SELECT COALESCE(MAX(total),0) FROM gc_groups WHERE chat_id=?',(cid,)).fetchone()[0])
    seen=int(c.execute('SELECT COUNT(*) FROM gc_seen WHERE chat_id=?',(cid,)).fetchone()[0])
    c.executemany('INSERT INTO gc42_baseline VALUES(?,?,?,?,?)',
        [(cid,'users_total',0,'',users),(cid,'group',0,'',group),(cid,'seen',0,'',seen)])
    c.execute("INSERT INTO gc42_baseline SELECT chat_id,'user',user_id,'',messages FROM gc_users WHERE chat_id=?",(cid,))
    c.execute("INSERT INTO gc42_baseline SELECT chat_id,'daily',user_id,day,messages FROM gc_daily WHERE chat_id=?",(cid,))
    c.execute("INSERT INTO gc42_baseline VALUES(?,'marker',0,'',?)",(cid,int(time.time())))

def append_sync(c,cid,mid,uid,t,day):
    c.execute('INSERT INTO gc42_events VALUES(?,?,?,?,?,?)',(cid,mid,uid,int(time.time()),t,day))

async def append(conn,cid,mid,uid,t,day):
    await conn.execute('INSERT INTO gc42_events VALUES(?,?,?,?,?,?)',
                       (cid,mid,uid,int(time.time()),t,day))

async def audit(conn,cid,day):
    cid=int(cid)
    # One SQL statement: a consistent SQLite snapshot, including other writers.
    sql='''WITH
    e AS (SELECT user_id,day,COUNT(*) n FROM gc42_events WHERE chat_id=:cid GROUP BY user_id,day),
    ue AS (SELECT user_id,SUM(n) n FROM e GROUP BY user_id),
    bu AS (SELECT user_id,value n FROM gc42_baseline WHERE chat_id=:cid AND kind='user'),
    bd AS (SELECT user_id,day,value n FROM gc42_baseline WHERE chat_id=:cid AND kind='daily'),
    uk AS (SELECT user_id FROM bu UNION SELECT user_id FROM ue UNION SELECT user_id FROM gc_users WHERE chat_id=:cid),
    dk AS (SELECT user_id,day FROM bd UNION SELECT user_id,day FROM e UNION SELECT user_id,day FROM gc_daily WHERE chat_id=:cid)
    SELECT
    (SELECT COUNT(*) FROM gc_seen WHERE chat_id=:cid) seen,
    (SELECT COALESCE(SUM(messages),0) FROM gc_users WHERE chat_id=:cid) users_total,
    (SELECT COALESCE(MAX(total),0) FROM gc_groups WHERE chat_id=:cid) group_total,
    (SELECT COALESCE(SUM(messages),0) FROM gc_daily WHERE chat_id=:cid AND day=:day) today,
    (SELECT COUNT(*) FROM gc42_events WHERE chat_id=:cid) evidenced,
    (SELECT COALESCE(MAX(value),0) FROM gc42_baseline WHERE chat_id=:cid AND kind='marker') baseline_at,
    (SELECT COALESCE(MAX(value),0) FROM gc42_baseline WHERE chat_id=:cid AND kind='seen') baseline_seen,
    (SELECT COALESCE(MAX(value),0) FROM gc42_baseline WHERE chat_id=:cid AND kind='group') baseline_group,
    (SELECT COUNT(*) FROM uk LEFT JOIN bu USING(user_id) LEFT JOIN ue USING(user_id)
      LEFT JOIN gc_users u ON u.chat_id=:cid AND u.user_id=uk.user_id
      WHERE COALESCE(u.messages,0)!=COALESCE(bu.n,0)+COALESCE(ue.n,0)) user_drift,
    (SELECT COUNT(*) FROM dk LEFT JOIN bd USING(user_id,day) LEFT JOIN e USING(user_id,day)
      LEFT JOIN gc_daily d ON d.chat_id=:cid AND d.user_id=dk.user_id AND d.day=dk.day
      WHERE COALESCE(d.messages,0)!=COALESCE(bd.n,0)+COALESCE(e.n,0)) daily_drift,
    (SELECT COUNT(*) FROM gc42_events e LEFT JOIN gc_seen s USING(chat_id,message_id)
      WHERE e.chat_id=:cid AND s.message_id IS NULL) missing_seen,
    (SELECT COUNT(*) FROM gc42_baseline WHERE chat_id=:cid AND kind='daily' AND day=:day) legacy_daily_rows
    '''
    async with conn.execute(sql,{'cid':cid,'day':str(day)}) as cur:
        row=await cur.fetchone()
        names=[x[0] for x in cur.description]
    r=dict(zip(names,map(int,row)))
    r['seen_drift']=r['seen']-r['baseline_seen']-r['evidenced']
    r['group_drift']=r['group_total']-r['baseline_group']-r['evidenced']
    r['aggregate_match']=r['seen']==r['users_total']==r['group_total']
    r['incremental_match']=bool(r['baseline_at']) and not any(r[k] for k in ('user_drift','daily_drift','missing_seen','seen_drift','group_drift'))
    r['historical_verified']=False
    return r
