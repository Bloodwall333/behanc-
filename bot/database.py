import asyncio
import json
import time
from pathlib import Path
import aiosqlite
from .config import DEFAULT_MEDIA

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=10000;
CREATE TABLE IF NOT EXISTS groups (
 chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
 enabled INTEGER NOT NULL DEFAULT 0, delay_seconds INTEGER NOT NULL DEFAULT 420,
 media TEXT NOT NULL, news_enabled INTEGER NOT NULL DEFAULT 0, games_enabled INTEGER NOT NULL DEFAULT 1, reports INTEGER NOT NULL DEFAULT 1,
 control_id INTEGER, control_thread INTEGER, version INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bindings (user_id INTEGER, chat_id INTEGER REFERENCES groups(chat_id) ON DELETE CASCADE, PRIMARY KEY(user_id,chat_id));
CREATE TABLE IF NOT EXISTS selections (user_id INTEGER PRIMARY KEY, chat_id INTEGER REFERENCES groups(chat_id) ON DELETE CASCADE, selected_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pending (
 chat_id INTEGER REFERENCES groups(chat_id) ON DELETE CASCADE, message_id INTEGER, media_type TEXT,
 created_at REAL, due_at REAL, attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
 thread_id INTEGER, kind TEXT NOT NULL DEFAULT 'media', sender_user_id INTEGER, PRIMARY KEY(chat_id,message_id)
);
CREATE INDEX IF NOT EXISTS pending_due ON pending(due_at,next_attempt);
CREATE TABLE IF NOT EXISTS audit (
 id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, message_id INTEGER, media_type TEXT,
 status TEXT, detail TEXT, created_at REAL, reported INTEGER NOT NULL DEFAULT 0, thread_id INTEGER,
 UNIQUE(chat_id,message_id)
);
CREATE INDEX IF NOT EXISTS audit_reports ON audit(reported,created_at);
CREATE TABLE IF NOT EXISTS errors (
 id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT UNIQUE, category TEXT, detail TEXT,
 chat_id INTEGER, occurrences INTEGER NOT NULL DEFAULT 1, first_at REAL, last_at REAL, resolved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS games (
 id TEXT PRIMARY KEY, chat_id INTEGER, message_id INTEGER, data TEXT, expires_at REAL
);
CREATE TABLE IF NOT EXISTS news_state (
 chat_id INTEGER PRIMARY KEY, message_id INTEGER, article_key TEXT, pinned INTEGER NOT NULL DEFAULT 0,
 pin_wanted INTEGER NOT NULL DEFAULT 0, sent_at REAL
);
CREATE TABLE IF NOT EXISTS news_seen (
 chat_id INTEGER, article_key TEXT, seen_at REAL, PRIMARY KEY(chat_id,article_key)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS content_settings (
 chat_id INTEGER REFERENCES groups(chat_id) ON DELETE CASCADE, kind TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 0, interval_min INTEGER NOT NULL, interval_max INTEGER NOT NULL,
 next_at REAL NOT NULL, options TEXT NOT NULL DEFAULT '{}', thread_id INTEGER,
 PRIMARY KEY(chat_id,kind)
);
CREATE TABLE IF NOT EXISTS publication_state (
 chat_id INTEGER REFERENCES groups(chat_id) ON DELETE CASCADE, kind TEXT NOT NULL,
 message_ids TEXT NOT NULL, content_key TEXT NOT NULL, sent_at REAL NOT NULL,
 PRIMARY KEY(chat_id,kind)
);
CREATE TABLE IF NOT EXISTS content_seen (
 chat_id INTEGER, kind TEXT NOT NULL, content_key TEXT NOT NULL, seen_at REAL NOT NULL,
 PRIMARY KEY(chat_id,kind,content_key)
);
CREATE TABLE IF NOT EXISTS media_exemptions (
 chat_id INTEGER REFERENCES groups(chat_id) ON DELETE CASCADE, user_id INTEGER NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1, changed_by INTEGER NOT NULL, updated_at REAL NOT NULL,
 PRIMARY KEY(chat_id,user_id)
);
CREATE TABLE IF NOT EXISTS translation_cache (
 cache_key TEXT PRIMARY KEY, translated TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS music_prefs (
 chat_id INTEGER PRIMARY KEY, limit_seconds INTEGER NOT NULL DEFAULT 0
 CHECK(limit_seconds BETWEEN 0 AND 7200)
);
CREATE TABLE IF NOT EXISTS voice_controls (
 chat_id INTEGER PRIMARY KEY REFERENCES groups(chat_id) ON DELETE CASCADE,
 mode TEXT NOT NULL DEFAULT 'off' CHECK(mode IN ('off','auto','manual')),
 updated_at REAL NOT NULL
);
PRAGMA user_version=6;
"""

# MG_GROUP_ISOLATION_62836
class Database:
    def __init__(self, path):
        self.path = Path(path)
        self.conn = None
        self.lock = asyncio.Lock()

    async def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(SCHEMA)
        columns = {row[1] for row in await (await self.conn.execute('PRAGMA table_info(pending)')).fetchall()}
        if 'sender_user_id' not in columns:
            await self.conn.execute('ALTER TABLE pending ADD COLUMN sender_user_id INTEGER')
        # Preserve legacy game statistics. Schema upgrades must not drop user tables.
        await self.conn.commit()

    async def close(self):
        if self.conn:
            async with self.lock:
                if self.conn:
                    await self.conn.close()
                    self.conn = None

    async def query(self, sql, params=(), one=False):
        async with self.lock:
            async with self.conn.execute(sql, params) as cur:
                rows = await cur.fetchall()
        values = [dict(row) for row in rows]
        return (values[0] if values else None) if one else values

    async def execute(self, sql, params=()):
        async with self.lock:
            try:
                await self.conn.execute(sql, params)
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def ensure_group(self, chat_id, title="", user_id=None):
        from .group_isolation_v62836 import current_group
        if int(chat_id) != current_group():
            raise ValueError('BEHANC: foreign group cannot be registered')
        async with self.lock:
            await self.conn.execute("INSERT INTO groups(chat_id,title,media,updated_at) VALUES(?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET title=CASE WHEN excluded.title='' THEN groups.title ELSE excluded.title END, active=1", (chat_id,title,json.dumps(DEFAULT_MEDIA),time.time()))
            if user_id:
                await self.conn.execute("INSERT OR IGNORE INTO bindings VALUES(?,?)",(user_id,chat_id))
            await self.conn.commit()
        return await self.group(chat_id)

    async def select_group(self, user_id, chat_id):
        from .group_isolation_v62836 import current_group
        if int(chat_id) != current_group():
            raise ValueError('BEHANC: foreign group cannot be selected')
        await self.execute("INSERT INTO selections(user_id,chat_id,selected_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id,selected_at=excluded.selected_at", (user_id, chat_id, time.time()))

    async def selected_group(self, user_id):
        from .group_isolation_v62836 import current_group
        _single_group=current_group()
        row = await self.query("SELECT chat_id FROM selections WHERE user_id=?", (user_id,), one=True)
        return _single_group if row and int(row["chat_id"]) == _single_group else None

    async def group(self, chat_id):
        row = await self.query("SELECT * FROM groups WHERE chat_id=?", (chat_id,), one=True)
        if row:
            row["media"] = json.loads(row["media"])
            for key in ("enabled","news_enabled","games_enabled","reports","active"):
                row[key] = bool(row[key])
        return row

    async def configure(self, chat_id, patch, expected=None):
        # Every mutation and its queue reconciliation is one transaction.
        async with self.lock:
            try:
                await self.conn.execute("BEGIN IMMEDIATE")
                cur = await self.conn.execute("SELECT * FROM groups WHERE chat_id=?",(chat_id,))
                row = await cur.fetchone()
                if row is None:
                    raise ValueError("Group not registered. Use /panel inside the group.")
                if expected is not None and row["version"] != expected:
                    raise ValueError("The settings changed. Refresh the control center and retry.")
                values = dict(patch)
                if "media" in values:
                    values["media"] = json.dumps(values["media"])
                # Callers validate against a strict whitelist before reaching this method.
                legal = {"enabled","delay_seconds","media","news_enabled","games_enabled","reports"}
                if set(values) - legal:
                    raise ValueError("Unsupported configuration field.")
                if values:
                    sql = ", ".join(f"{key}=?" for key in values)
                    await self.conn.execute(f"UPDATE groups SET {sql},version=version+1,updated_at=? WHERE chat_id=?",(*values.values(),time.time(),chat_id))
                cur = await self.conn.execute("SELECT * FROM groups WHERE chat_id=?",(chat_id,))
                current = await cur.fetchone()
                if not current["enabled"]:
                    await self.conn.execute("DELETE FROM pending WHERE chat_id=? AND kind='media'",(chat_id,))
                else:
                    types = json.loads(current["media"])
                    await self.conn.execute(f"DELETE FROM pending WHERE chat_id=? AND kind='media' AND media_type NOT IN ({','.join('?' for _ in types)})",(chat_id,*types))
                    if "delay_seconds" in patch:
                        await self.conn.execute("UPDATE pending SET due_at=created_at+? WHERE chat_id=? AND kind='media'",(current["delay_seconds"],chat_id))
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise
        return await self.group(chat_id)

    async def enqueue(self, chat_id, message_id, media_type, created_at, due_at, thread_id=None, kind="media", sender_user_id=None):
        await self.execute("INSERT OR IGNORE INTO pending(chat_id,message_id,media_type,created_at,due_at,thread_id,kind,sender_user_id) VALUES(?,?,?,?,?,?,?,?)",(chat_id,message_id,media_type,created_at,due_at,thread_id,kind,sender_user_id))

    async def due(self, limit=80):
        # The scope table was made by an old migration only; without it this query failed on every tick.
        from .group_isolation_v62836 import current_group
        return await self.query("SELECT p.* FROM pending p JOIN groups g ON g.chat_id=p.chat_id WHERE p.due_at<=? AND p.next_attempt<=? AND g.active=1 AND g.chat_id=? AND (p.kind!='media' OR g.enabled=1) ORDER BY p.due_at LIMIT ?",(time.time(),time.time(),current_group(),limit))

    async def is_exempt(self, chat_id, user_id):
        if user_id is None: return False
        row = await self.query('SELECT enabled FROM media_exemptions WHERE chat_id=? AND user_id=?', (chat_id,user_id), one=True)
        return bool(row and row['enabled'])

    async def set_exemption(self, chat_id, user_id, enabled, changed_by):
        async with self.lock:
            try:
                await self.conn.execute('BEGIN IMMEDIATE')
                await self.conn.execute('INSERT INTO media_exemptions VALUES(?,?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET enabled=excluded.enabled,changed_by=excluded.changed_by,updated_at=excluded.updated_at', (chat_id,user_id,int(enabled),changed_by,time.time()))
                canceled = 0
                if enabled:
                    cur = await self.conn.execute("DELETE FROM pending WHERE chat_id=? AND sender_user_id=? AND kind='media'", (chat_id,user_id))
                    canceled = cur.rowcount
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise
        return canceled

    async def finish(self, row, status, detail=""):
        async with self.lock:
            try:
                await self.conn.execute("BEGIN IMMEDIATE")
                if row["kind"] == "media":
                    await self.conn.execute("INSERT OR IGNORE INTO audit(chat_id,message_id,media_type,status,detail,created_at,thread_id) VALUES(?,?,?,?,?,?,?)",(row["chat_id"],row["message_id"],row["media_type"],status,detail,time.time(),row["thread_id"]))
                await self.conn.execute("DELETE FROM pending WHERE chat_id=? AND message_id=?",(row["chat_id"],row["message_id"]))
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def retry(self, row, seconds):
        await self.execute("UPDATE pending SET attempts=attempts+1,next_attempt=? WHERE chat_id=? AND message_id=?",(time.time()+seconds,row["chat_id"],row["message_id"]))

    async def error(self, fingerprint, category, detail, chat_id=None):
        now = time.time()
        await self.execute("INSERT INTO errors(fingerprint,category,detail,chat_id,first_at,last_at) VALUES(?,?,?,?,?,?) ON CONFLICT(fingerprint) DO UPDATE SET occurrences=occurrences+1,last_at=excluded.last_at,resolved=0",(fingerprint,category,detail,chat_id,now,now))

    async def maintenance(self, days=30):
        cutoff = time.time()-days*86400
        async with self.lock:
            for table, column in (("audit","created_at"),("errors","last_at"),("news_seen","seen_at")):
                await self.conn.execute(f"DELETE FROM {table} WHERE {column}<?",(cutoff,))
            await self.conn.execute("DELETE FROM games WHERE expires_at<?",(time.time(),))
            await self.conn.execute("DELETE FROM content_seen WHERE seen_at<?", (cutoff,))
            await self.conn.execute("DELETE FROM translation_cache WHERE created_at<?", (cutoff,))
            await self.conn.execute("DELETE FROM translation_cache WHERE cache_key IN (SELECT cache_key FROM translation_cache ORDER BY created_at DESC LIMIT -1 OFFSET 5000)")
            await self.conn.execute("DELETE FROM content_seen WHERE rowid IN (SELECT rowid FROM content_seen ORDER BY seen_at DESC LIMIT -1 OFFSET 12000)")
            await self.conn.commit()
