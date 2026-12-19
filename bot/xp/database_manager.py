"""Isolated SQLite WAL store for accepted messages, XP, ranking, privacy and outbox.

No main bot schema modifications. All message accounting is serialized in BEGIN
IMMEDIATE transactions, providing exactly-once *database* effects for repeats.
Delivery to Telegram is best-effort because the Bot API has no idempotency key.
"""
from __future__ import annotations
from ..runtime_xp_v628424 import retry_xp as retry_xp424
import asyncio
import time
from pathlib import Path
from collections import defaultdict
import aiosqlite
from ..sqlite_jobs import job
from .xp_engine import calculate_level, award_xp, detect_level_up

SCHEMA = """
CREATE TABLE IF NOT EXISTS xp_users (
 chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, name TEXT NOT NULL,
 username TEXT, messages INTEGER NOT NULL DEFAULT 0, xp INTEGER NOT NULL DEFAULT 0,
 level INTEGER NOT NULL DEFAULT 0, media INTEGER NOT NULL DEFAULT 0,
 partial INTEGER NOT NULL DEFAULT 0, first_at INTEGER NOT NULL, last_at INTEGER NOT NULL,
 last_fingerprint TEXT, fingerprint_at INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY (chat_id,user_id));
CREATE INDEX IF NOT EXISTS xp_leaderboard ON xp_users(chat_id,xp DESC,messages DESC,user_id ASC);
CREATE INDEX IF NOT EXISTS xp_user_global ON xp_users(user_id);
CREATE TABLE IF NOT EXISTS xp_media_categories (
 chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,kind TEXT NOT NULL,
 count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,user_id,kind));
CREATE TABLE IF NOT EXISTS xp_events (
 chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
 received_at INTEGER NOT NULL, accepted INTEGER NOT NULL,
 PRIMARY KEY(chat_id,user_id,message_id));
CREATE INDEX IF NOT EXISTS xp_events_by_user ON xp_events(chat_id,user_id,received_at);
CREATE INDEX IF NOT EXISTS xp_events_by_age ON xp_events(received_at);
CREATE TABLE IF NOT EXISTS xp_levels (
 chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, level INTEGER NOT NULL,
 reached_at INTEGER NOT NULL, PRIMARY KEY(chat_id,user_id,level));
CREATE TABLE IF NOT EXISTS xp_notifications (
 chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL, level INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
 next_at INTEGER NOT NULL DEFAULT 0, telegram_message_id INTEGER,
 last_error TEXT, created_at INTEGER NOT NULL, claimed_at INTEGER,
 PRIMARY KEY(chat_id,user_id,level));
CREATE INDEX IF NOT EXISTS xp_outbox_next ON xp_notifications(state,next_at);
CREATE TABLE IF NOT EXISTS xp_settings (
 chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1,
 announce INTEGER NOT NULL DEFAULT 1, telegraph INTEGER NOT NULL DEFAULT 1,
 image_ranking INTEGER NOT NULL DEFAULT 1, antispam INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS xp_privacy (
 user_id INTEGER PRIMARY KEY, publish_profile INTEGER NOT NULL DEFAULT 0,
 detailed INTEGER NOT NULL DEFAULT 0, tracking_enabled INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS xp_pages (
 chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,kind TEXT NOT NULL,
 url TEXT NOT NULL,path TEXT NOT NULL, fingerprint TEXT NOT NULL,
 updated_at INTEGER NOT NULL, PRIMARY KEY(chat_id,user_id,kind));
CREATE TABLE IF NOT EXISTS xp_cover (
 chat_id INTEGER PRIMARY KEY, url TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS xp_daily (
 chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL, day TEXT NOT NULL,
 messages INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,user_id,day));
CREATE TABLE IF NOT EXISTS xp_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
"""



def _invalidates(fn):
    """Writers of xp_settings/xp_privacy drop the read cache again once committed."""
    import functools
    @functools.wraps(fn)
    async def call(self,*args,**kwargs):
        try:
            return await fn(self,*args,**kwargs)
        finally:
            self._cache.clear()
    return call

def _accept_tx(c,chat_id,user_id,message_id,name,username,t,fingerprint,media,media_kind,antispam,announce):
    c.execute('BEGIN IMMEDIATE')
    try:
        if c.execute('INSERT OR IGNORE INTO xp_events VALUES (?,?,?,?,?)',
                     (chat_id,user_id,message_id,t,0)).rowcount == 0:
            c.commit()
            return {'accepted':False,'reason':'duplicate'}
        previous = c.execute('SELECT * FROM xp_users WHERE chat_id=? AND user_id=?',(chat_id,user_id)).fetchone()
        # Reject rapid messages and identical adjacent content within 90 sec.
        if previous and antispam and (
            t - int(previous['last_at']) < 2 or
            (fingerprint == previous['last_fingerprint'] and t - int(previous['fingerprint_at']) < 90)
        ):
            c.commit()
            return {'accepted':False,'reason':'rate_or_repetition'}
        before = int(previous['messages']) if previous else 0
        after = before + 1
        lvl = calculate_level(after)
        xp = award_xp(after)
        if previous:
            c.execute('''UPDATE xp_users SET name=?,username=?, messages=?,xp=?,level=?,media=media+?,
                partial=?,last_at=?,last_fingerprint=?,fingerprint_at=? WHERE chat_id=? AND user_id=?''',
                (name,username,after,xp,lvl,int(media),after%5,t,fingerprint,t,chat_id,user_id))
        else:
            c.execute('''INSERT INTO xp_users
                (chat_id,user_id,name,username,messages,xp,level,media,partial,first_at,last_at,last_fingerprint,fingerprint_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (chat_id,user_id,name,username,after,xp,lvl,int(media),after%5,t,t,fingerprint,t))
        c.execute('UPDATE xp_events SET accepted=1 WHERE chat_id=? AND user_id=? AND message_id=?',
                  (chat_id,user_id,message_id))
        if media_kind in ('photo','video','audio','voice','document','animation','video_note'):
            c.execute('''INSERT INTO xp_media_categories VALUES(?,?,?,1)
                ON CONFLICT(chat_id,user_id,kind) DO UPDATE SET count=count+1''',
                (chat_id,user_id,media_kind))
        day = time.strftime('%Y-%m-%d',time.gmtime(t))
        c.execute('''INSERT INTO xp_daily VALUES(?,?,?,1) ON CONFLICT(chat_id,user_id,day)
            DO UPDATE SET messages=messages+1''',(chat_id,user_id,day))
        levels=detect_level_up(before,after)
        for reached in levels:
            c.execute('INSERT OR IGNORE INTO xp_levels VALUES(?,?,?,?)',(chat_id,user_id,reached,t))
        if announce and levels:
            # One notification for the final level; do not repeat intermediate levels.
            c.execute('''INSERT OR IGNORE INTO xp_notifications
                (chat_id,user_id,level,state,created_at) VALUES (?,?,?,'pending',?)''',
                (chat_id,user_id,levels[-1],t))
        c.commit()
        return {'accepted':True,'messages':after,'xp':xp,'level':lvl,'levels':levels,
                'partial':after%5,'xp_awarded':xp-award_xp(before)}
    except BaseException:
        c.rollback()
        raise

class XPDatabase:
    def __init__(self, path):
        self.path = Path(path)
        self.db = None
        self.lock = asyncio.Lock()
        self._cache = {}

    async def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = await aiosqlite.connect(self.path, timeout=3)
        self.db.row_factory = aiosqlite.Row
        await self.db.execute('PRAGMA journal_mode=WAL')
        await self.db.execute('PRAGMA synchronous=NORMAL')  # no fsync per message commit
        await self.db.execute('PRAGMA busy_timeout=2000')
        await self.db.execute('PRAGMA foreign_keys=ON')
        await self.db.executescript(SCHEMA)
        # Additive migration for installations that previously used a reduced XP schema.
        async with self.db.execute('PRAGMA table_info(xp_privacy)') as cur:
            columns={row['name'] for row in await cur.fetchall()}
        if 'tracking_enabled' not in columns:
            await self.db.execute('ALTER TABLE xp_privacy ADD COLUMN tracking_enabled INTEGER NOT NULL DEFAULT 1')
        if 'detailed' not in columns:
            await self.db.execute('ALTER TABLE xp_privacy ADD COLUMN detailed INTEGER NOT NULL DEFAULT 0')
        await self.db.execute('PRAGMA user_version=2')
        await self.db.execute("INSERT OR IGNORE INTO xp_meta VALUES ('formula_version','1')")
        await self.db.commit()

    async def prune_events(self, days=90, batch=1000, now=None):
        """Delete xp_events older than `days` in small indexed batches; the lock is released between batches."""
        cutoff = int((now if now is not None else time.time()) - days*86400)
        removed = 0
        while self.db is not None:
            async with self.lock:
                cursor = await self.db.execute(
                    'DELETE FROM xp_events WHERE rowid IN '
                    '(SELECT rowid FROM xp_events WHERE received_at<? LIMIT ?)', (cutoff, batch))
                await self.db.commit()
            removed += max(0, cursor.rowcount)
            if cursor.rowcount < batch:
                break
            await asyncio.sleep(0.05)
        return removed

    async def close(self):
        if self.db:
            await self.db.close()
            self.db = None

    async def settings(self, chat_id):
        # Read on every message: cached, dropped by every writer below (one process owns this DB).
        hit = self._cache.get(('s', chat_id))
        if hit and hit[0] > time.monotonic():
            return dict(hit[1])
        async with self.db.execute('SELECT * FROM xp_settings WHERE chat_id=?',(chat_id,)) as cur:
            row = await cur.fetchone()
        value = dict(row) if row else dict(enabled=1,announce=1,telegraph=1,image_ranking=1,antispam=1)
        self._remember(('s', chat_id), value)
        return dict(value)

    def _remember(self, key, value):
        if len(self._cache) > 4096:
            self._cache.clear()
        self._cache[key] = (time.monotonic() + 60, value)

    @_invalidates
    async def set_setting(self, chat_id, key, value):
        if key not in {'enabled','announce','telegraph','image_ranking','antispam'}:
            raise ValueError('unknown option')
        self._cache.pop(('s', chat_id), None)
        async with self.lock:
            await self.db.execute('INSERT OR IGNORE INTO xp_settings(chat_id) VALUES (?)',(chat_id,))
            await self.db.execute(f'UPDATE xp_settings SET {key}=? WHERE chat_id=?',(int(bool(value)),chat_id))
            await self.db.commit()

    @retry_xp424  # BE424_RUNTIME_XP
    async def accept(self, *, chat_id, user_id, message_id, name, username,
                     timestamp, fingerprint, media=False, media_kind=None, antispam=True, announce=True):
        """Commit dedup and XP in one transaction; return level-up decision."""
        t = max(1,int(timestamp))
        async with self.lock:
            # One writer-thread job (was ~12 thread hops per message); identical statements and transaction.
            return await job(self.db,_accept_tx,chat_id,user_id,message_id,name,username,t,
                             fingerprint,media,media_kind,antispam,announce)

    async def user(self, chat_id, user_id):
        async with self.db.execute('SELECT * FROM xp_users WHERE chat_id=? AND user_id=?',
                                   (chat_id,user_id)) as cur:
            row=await cur.fetchone()
        return dict(row) if row else None

    async def global_messages(self,user_id):
        async with self.db.execute('SELECT COALESCE(SUM(messages),0) FROM xp_users WHERE user_id=?',(user_id,)) as cur:
            return int((await cur.fetchone())[0])

    async def top(self, chat_id, limit=10):
        async with self.db.execute('SELECT * FROM xp_users WHERE chat_id=? ORDER BY xp DESC,messages DESC,user_id ASC LIMIT ?',
                                   (chat_id,min(50,max(1,limit)))) as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def rank(self, chat_id, user_id):
        row=await self.user(chat_id,user_id)
        if not row:return None
        async with self.db.execute('''SELECT COUNT(*)+1 FROM xp_users WHERE chat_id=? AND
            (xp>? OR (xp=? AND messages>?) OR (xp=? AND messages=? AND user_id<?))''',
            (chat_id,row['xp'],row['xp'],row['messages'],row['xp'],row['messages'],user_id)) as cur:
            return int((await cur.fetchone())[0])

    async def history(self,chat_id,user_id):
        async with self.db.execute('SELECT level,reached_at FROM xp_levels WHERE chat_id=? AND user_id=? ORDER BY level DESC LIMIT 15',
                                   (chat_id,user_id)) as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def daily(self,chat_id,user_id):
        async with self.db.execute('SELECT day,messages FROM xp_daily WHERE chat_id=? AND user_id=? ORDER BY day DESC LIMIT 90',
                                   (chat_id,user_id)) as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def media_categories(self,chat_id,user_id):
        async with self.db.execute('SELECT kind,count FROM xp_media_categories WHERE chat_id=? AND user_id=? ORDER BY kind',
                                   (chat_id,user_id)) as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def privacy(self,user_id):
        hit=self._cache.get(('p',user_id))
        if hit and hit[0]>time.monotonic():
            return dict(hit[1])
        async with self.db.execute('SELECT * FROM xp_privacy WHERE user_id=?',(user_id,)) as cur:
            row=await cur.fetchone()
        value=dict(row) if row else {'user_id':user_id,'publish_profile':0,'detailed':0,'tracking_enabled':1}
        self._remember(('p',user_id),value)
        return dict(value)

    @_invalidates
    async def set_privacy(self,user_id,enabled):
        self._cache.pop(('p',user_id),None)
        async with self.lock:
            await self.db.execute('INSERT INTO xp_privacy(user_id,publish_profile) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET publish_profile=excluded.publish_profile',
                                  (user_id,int(bool(enabled))))
            await self.db.commit()

    async def due_notifications(self, now=None,limit=6):
        t=int(now or time.time())
        async with self.lock:
            await self.db.execute('BEGIN IMMEDIATE')
            try:
                # Sending state is not resent blindly (possibly delivered before crash).
                async with self.db.execute('''SELECT chat_id,user_id,level,attempts FROM xp_notifications
                    WHERE state IN ('pending','failed') AND next_at<=? AND attempts<4
                    ORDER BY created_at LIMIT ?''',(t,limit)) as cur:
                    rows=[dict(r) for r in await cur.fetchall()]
                for r in rows:
                    await self.db.execute('''UPDATE xp_notifications SET state='sending',attempts=attempts+1,
                        claimed_at=? WHERE chat_id=? AND user_id=? AND level=?''',
                        (t,r['chat_id'],r['user_id'],r['level']))
                await self.db.commit()
                return rows
            except BaseException:
                await self.db.rollback()
                raise

    async def finish_notification(self,chat_id,user_id,level,telegram_id=None,error=None,retry_delay=300):
        async with self.lock:
            if error:
                await self.db.execute('''UPDATE xp_notifications SET state='failed',last_error=?,next_at=?
                    WHERE chat_id=? AND user_id=? AND level=?''',
                    (str(error)[:80],int(time.time())+retry_delay,chat_id,user_id,level))
            else:
                await self.db.execute('''UPDATE xp_notifications SET state='sent',telegram_message_id=?,last_error=NULL
                    WHERE chat_id=? AND user_id=? AND level=?''',
                    (telegram_id,chat_id,user_id,level))
            await self.db.commit()

    async def get_cover(self,chat_id):
        async with self.db.execute('SELECT url FROM xp_cover WHERE chat_id=?',(chat_id,)) as cur:
            row=await cur.fetchone()
        return row[0] if row else ''

    @_invalidates
    async def set_detail(self,user_id,enabled):
        self._cache.pop(('p',user_id),None)
        async with self.lock:
            await self.db.execute('''INSERT INTO xp_privacy(user_id,detailed) VALUES (?,?)
                ON CONFLICT(user_id) DO UPDATE SET detailed=excluded.detailed''',(user_id,int(bool(enabled))))
            await self.db.commit()

    @_invalidates
    async def set_tracking(self,user_id,enabled):
        self._cache.pop(('p',user_id),None)
        async with self.lock:
            await self.db.execute('''INSERT INTO xp_privacy(user_id,tracking_enabled) VALUES (?,?)
                ON CONFLICT(user_id) DO UPDATE SET tracking_enabled=excluded.tracking_enabled''',(user_id,int(bool(enabled))))
            await self.db.commit()

    async def set_cover(self,chat_id,url):
        async with self.lock:
            await self.db.execute('''INSERT INTO xp_cover VALUES (?,?) ON CONFLICT(chat_id)
                DO UPDATE SET url=excluded.url''',(chat_id,url))
            await self.db.commit()

    async def get_page(self,chat_id,user_id,kind):
        async with self.db.execute('SELECT * FROM xp_pages WHERE chat_id=? AND user_id=? AND kind=?',
                                   (chat_id,user_id,kind)) as cur:
            row=await cur.fetchone()
        return dict(row) if row else None

    async def set_page(self,chat_id,user_id,kind,url,path,fingerprint):
        async with self.lock:
            await self.db.execute('''INSERT INTO xp_pages VALUES (?,?,?,?,?,?,?) ON CONFLICT(chat_id,user_id,kind)
                DO UPDATE SET url=excluded.url,path=excluded.path,fingerprint=excluded.fingerprint,updated_at=excluded.updated_at''',
                (chat_id,user_id,kind,url,path,fingerprint,int(time.time())))
            await self.db.commit()

    @_invalidates
    async def delete_user(self,user_id):
        self._cache.pop(('p',user_id),None)
        async with self.lock:
            await self.db.execute('BEGIN IMMEDIATE')
            try:
                for table in ('xp_users','xp_events','xp_levels','xp_notifications','xp_daily','xp_media_categories'):
                    await self.db.execute(f'DELETE FROM {table} WHERE user_id=?',(user_id,))
                await self.db.execute('DELETE FROM xp_pages WHERE user_id=?',(user_id,))
                await self.db.execute('DELETE FROM xp_privacy WHERE user_id=?',(user_id,))
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
