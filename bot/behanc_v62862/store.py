"""Small independent state store. Disk work is confined to worker threads."""
from __future__ import annotations

import asyncio
from contextlib import closing
from pathlib import Path
import json
import os
import sqlite3
import time


class Store:
    def __init__(self, directory):
        self.directory = Path(directory) / 'behanc62'
        self.path = self.directory / 'state.sqlite3'
        self.lock = asyncio.Lock()

    def _run(self, sql, args=(), *, many=False, fetch=False):
        if self.directory.is_symlink() or self.path.is_symlink():
            raise OSError('unsafe behanc state path')
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(self.path, timeout=2)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA busy_timeout=2000')
            with conn:
                cur = conn.executemany(sql, args) if many else conn.execute(sql, args)
                result = [dict(r) for r in cur.fetchall()] if fetch else cur.lastrowid
        os.chmod(self.path, 0o600)
        return result

    def _init(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.directory.is_symlink() or self.path.is_symlink():
            raise OSError('unsafe behanc state path')
        with closing(sqlite3.connect(self.path, timeout=2)) as conn:
            conn.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS incidents(
                ref TEXT PRIMARY KEY, area TEXT NOT NULL, chat_id INTEGER,
                kind TEXT NOT NULL, detail TEXT NOT NULL, first_at INTEGER NOT NULL,
                last_at INTEGER NOT NULL, hits INTEGER NOT NULL DEFAULT 1);
            CREATE INDEX IF NOT EXISTS incident_scope ON incidents(chat_id,last_at);
            CREATE TABLE IF NOT EXISTS notes(
                chat_id INTEGER NOT NULL, name TEXT NOT NULL, body TEXT NOT NULL,
                actor INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                PRIMARY KEY(chat_id,name));
            CREATE TABLE IF NOT EXISTS warnings(
                id INTEGER PRIMARY KEY,chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                actor INTEGER NOT NULL,reason TEXT NOT NULL,at INTEGER NOT NULL,active INTEGER NOT NULL DEFAULT 1);
            CREATE INDEX IF NOT EXISTS warning_scope ON warnings(chat_id,user_id,active);
            CREATE TABLE IF NOT EXISTS audit(
                id INTEGER PRIMARY KEY,chat_id INTEGER NOT NULL,actor INTEGER NOT NULL,
                action TEXT NOT NULL,target INTEGER,detail TEXT NOT NULL,at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS permissions(
                chat_id INTEGER NOT NULL,category TEXT NOT NULL,snapshot TEXT NOT NULL,
                PRIMARY KEY(chat_id,category));
            CREATE TABLE IF NOT EXISTS capabilities(
                chat_id INTEGER PRIMARY KEY,report TEXT NOT NULL,at INTEGER NOT NULL);
            ''')
        os.chmod(self.path, 0o600)

    async def open(self):
        await asyncio.to_thread(self._init)

    async def query(self, sql, args=()):
        async with self.lock:
            return await asyncio.to_thread(self._run, sql, args, fetch=True)

    async def execute(self, sql, args=()):
        async with self.lock:
            return await asyncio.to_thread(self._run, sql, args)

    async def incidents(self, rows):
        if not rows:
            return
        sql = '''INSERT INTO incidents(ref,area,chat_id,kind,detail,first_at,last_at,hits)
            VALUES(?,?,?,?,?,?,?,1) ON CONFLICT(ref) DO UPDATE SET
            last_at=excluded.last_at,hits=incidents.hits+1,detail=excluded.detail'''
        async with self.lock:
            await asyncio.to_thread(self._run, sql, rows, many=True)

    async def prune(self):
        await self.execute('DELETE FROM incidents WHERE last_at<?', (int(time.time())-90*86400,))
        await self.execute('DELETE FROM incidents WHERE ref NOT IN (SELECT ref FROM incidents ORDER BY last_at DESC LIMIT 5000)')
        await self.execute('DELETE FROM audit WHERE at<?', (int(time.time())-90*86400,))
        await self.execute('DELETE FROM warnings WHERE active=0 AND at<?', (int(time.time())-90*86400,))

    async def audit(self, chat_id, actor, action, target=None, detail=''):
        return await self.execute('INSERT INTO audit(chat_id,actor,action,target,detail,at) VALUES(?,?,?,?,?,?)',
                                  (chat_id, actor, action, target, str(detail)[:500], int(time.time())))

    async def capabilities(self, chat_id, report):
        await self.execute('INSERT OR REPLACE INTO capabilities VALUES(?,?,?)',
                           (chat_id, json.dumps(report, ensure_ascii=False), int(time.time())))
