"""Separate WAL database; no access or schema changes to bot.db."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import time
import aiosqlite

from .common import uid

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
 id TEXT PRIMARY KEY, owner INTEGER NOT NULL, chat INTEGER NOT NULL,
 title TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open',
 payload TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
CREATE INDEX IF NOT EXISTS cases_owner ON cases(owner,chat,updated DESC);
CREATE TABLE IF NOT EXISTS sessions (
 id TEXT PRIMARY KEY, owner INTEGER NOT NULL, chat INTEGER NOT NULL,
 kind TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL);
CREATE INDEX IF NOT EXISTS sessions_owner ON sessions(owner,chat,created DESC);
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, owner INTEGER NOT NULL, chat INTEGER NOT NULL,
 kind TEXT NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL,
 created REAL NOT NULL, updated REAL NOT NULL);
CREATE INDEX IF NOT EXISTS jobs_owner ON jobs(owner,chat,updated DESC);
CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, payload TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS panels (
 owner INTEGER NOT NULL, chat INTEGER NOT NULL, message INTEGER NOT NULL,
 signature TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
 PRIMARY KEY(owner, chat));
CREATE TABLE IF NOT EXISTS prompts (
 owner INTEGER NOT NULL, chat INTEGER NOT NULL, message INTEGER NOT NULL,
 action TEXT NOT NULL, case_id TEXT, expires REAL NOT NULL,
 PRIMARY KEY(owner,chat,message));
PRAGMA user_version=1;
"""


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.db = None
        self.lock = asyncio.Lock()

    async def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = await aiosqlite.connect(self.path, timeout=5)
        os.chmod(self.path, 0o600)
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA journal_mode=WAL")
        await self.db.execute("PRAGMA busy_timeout=5000")
        await self.db.execute("PRAGMA synchronous=NORMAL")
        await self.db.executescript(SCHEMA)
        # Never replay an uncertain publication after a process restart.
        await self.db.execute("UPDATE jobs SET state='interrupted',updated=? WHERE state IN ('queued','running')", (time.time(),))
        await self.db.commit()
        await self.maintenance()

    async def close(self):
        if self.db:
            await self.db.close()
            self.db = None

    async def query(self, sql, args=(), *, one=False):
        async with self.lock:
            async with self.db.execute(sql, args) as cur:
                rows = await cur.fetchone() if one else await cur.fetchall()
        return dict(rows) if one and rows else (None if one else [dict(r) for r in rows])

    async def execute(self, sql, args=()):
        async with self.lock:
            async with self.db.execute(sql, args) as cur:
                count = cur.rowcount
            await self.db.commit()
        return count

    @staticmethod
    def decode(row):
        if row:
            row["payload"] = json.loads(row["payload"])
        return row

    async def case(self, case_id, owner, chat):
        return self.decode(await self.query("SELECT * FROM cases WHERE id=? AND owner=? AND chat=?", (case_id, owner, chat), one=True))

    async def cases(self, owner, chat, state="all", offset=0):
        return await self.query("SELECT id,title,state,updated FROM cases WHERE owner=? AND chat=? AND (?='all' OR state=?) ORDER BY updated DESC LIMIT 9 OFFSET ?", (owner, chat, state, state, offset))

    async def new_case(self, owner, chat, title, plan):
        now, key = time.time(), uid()
        async with self.lock:
            async with self.db.execute("SELECT COUNT(*) FROM cases WHERE owner=?", (owner,)) as cur:
                if (await cur.fetchone())[0] >= 250:
                    raise ValueError("Investigation limit reached (250 per user). Export existing cases first.")
            payload = {"plan": plan, "notes": [], "evidence": [], "map_url": "", "revision": 1}
            await self.db.execute("INSERT INTO cases VALUES(?,?,?,?,'open',?,?,?)", (key, owner, chat, title, json.dumps(payload, ensure_ascii=False), now, now))
            await self.db.commit()
        return await self.case(key, owner, chat)

    async def change_case(self, case_id, owner, chat, *, note=None, evidence=None, state=None, map_url=None, map_revision=None):
        async with self.lock:
            async with self.db.execute("SELECT * FROM cases WHERE id=? AND owner=? AND chat=?", (case_id, owner, chat)) as cur:
                row = await cur.fetchone()
            if not row:
                raise PermissionError("This investigation belongs to another user or chat.")
            data = json.loads(row["payload"])
            if note:
                if len(data["notes"]) >= 100:
                    raise ValueError("Maximum 100 notes per investigation.")
                data["notes"].append({"text": note[:1500], "at": time.time()})
            if evidence:
                known = {x["url"] for x in data["evidence"]}
                for item in evidence:
                    if item["url"] not in known and len(data["evidence"]) < 100:
                        data["evidence"].append(item)
                        known.add(item["url"])
            if note or evidence or state:
                data["revision"] += 1
                # The old public page remains a historical snapshot until republished.
                data["map_stale"] = bool(data.get("map_url"))
            if map_url is not None:
                data["map_url"] = map_url
                data["map_revision"] = map_revision if map_revision is not None else data["revision"]
                data["map_stale"] = data["map_revision"] != data["revision"]
            await self.db.execute("UPDATE cases SET payload=?,state=?,updated=? WHERE id=?", (json.dumps(data, ensure_ascii=False), state or row["state"], time.time(), case_id))
            await self.db.commit()
        return await self.case(case_id, owner, chat)

    async def session(self, key, owner, chat):
        return self.decode(await self.query("SELECT * FROM sessions WHERE id=? AND owner=? AND chat=? AND expires>?", (key, owner, chat, time.time()), one=True))

    async def save_session(self, owner, chat, kind, data, key=None):
        key = key or uid()
        now = time.time()
        await self.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,expires=excluded.expires", (key, owner, chat, kind, json.dumps(data, ensure_ascii=False), now, now + 7 * 86400))
        await self.execute("DELETE FROM sessions WHERE owner=? AND id NOT IN (SELECT id FROM sessions WHERE owner=? ORDER BY created DESC LIMIT 40)", (owner, owner))
        return key

    async def recent(self, owner, chat):
        rows = await self.query("SELECT * FROM sessions WHERE owner=? AND chat=? AND expires>? ORDER BY created DESC LIMIT 8", (owner, chat, time.time()))
        return [self.decode(row) for row in rows]

    async def cache_get(self, key):
        row = await self.query("SELECT payload FROM cache WHERE key=? AND expires>?", (key, time.time()), one=True)
        return json.loads(row["payload"]) if row else None

    async def cache_put(self, key, data, ttl):
        await self.execute("INSERT INTO cache VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET payload=excluded.payload,expires=excluded.expires", (key, json.dumps(data, ensure_ascii=False), time.time() + ttl))

    async def panel(self, owner, chat):
        return await self.query("SELECT message,signature FROM panels WHERE owner=? AND chat=?", (owner, chat), one=True)

    async def save_panel(self, owner, chat, message, signature=""):
        await self.execute("INSERT INTO panels(owner,chat,message,signature,updated) VALUES(?,?,?,?,?) "
                           "ON CONFLICT(owner,chat) DO UPDATE SET message=excluded.message, "
                           "signature=excluded.signature,updated=excluded.updated",
                           (owner, chat, message, signature, time.time()))

    async def prompt(self, owner, chat, message, action, case_id=None):
        await self.execute("INSERT OR REPLACE INTO prompts VALUES(?,?,?,?,?,?)", (owner, chat, message, action, case_id, time.time() + 900))

    async def take_prompt(self, owner, chat, message):
        async with self.lock:
            async with self.db.execute("SELECT * FROM prompts WHERE owner=? AND chat=? AND message=? AND expires>?", (owner, chat, message, time.time())) as cur:
                row = await cur.fetchone()
            if row:
                await self.db.execute("DELETE FROM prompts WHERE owner=? AND chat=? AND message=?", (owner, chat, message))
                await self.db.commit()
        return dict(row) if row else None

    async def job(self, key):
        return self.decode(await self.query("SELECT * FROM jobs WHERE id=?", (key,), one=True))

    async def new_job(self, owner, chat, kind, payload):
        key, now = uid(), time.time()
        await self.execute("INSERT INTO jobs VALUES(?,?,?,?,'queued',?,?,?)", (key, owner, chat, kind, json.dumps(payload, ensure_ascii=False), now, now))
        return key

    async def job_state(self, key, state):
        await self.execute("UPDATE jobs SET state=?,updated=? WHERE id=?", (state, time.time(), key))

    async def jobs(self, owner, chat):
        return await self.query("SELECT id,kind,state,created,updated FROM jobs WHERE owner=? AND chat=? ORDER BY created DESC LIMIT 8", (owner, chat))

    async def maintenance(self):
        now = time.time()
        async with self.lock:
            for sql, args in [
                ("DELETE FROM cache WHERE expires<?", (now,)),
                ("DELETE FROM cache WHERE key IN (SELECT key FROM cache ORDER BY expires DESC LIMIT -1 OFFSET 4000)", ()),
                ("DELETE FROM sessions WHERE expires<?", (now,)),
                ("DELETE FROM sessions WHERE id IN (SELECT id FROM sessions ORDER BY created DESC LIMIT -1 OFFSET 2000)", ()),
                ("DELETE FROM prompts WHERE expires<?", (now,)),
                ("DELETE FROM jobs WHERE state NOT IN ('queued','running') AND updated<?", (now - 30 * 86400,))]:
                await self.db.execute(sql, args)
            await self.db.commit()

