"""Independent SQLite state. No changes to the existing XP or moderation DB."""
from __future__ import annotations
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

TZ = ZoneInfo('America/Bahia')


def day_at(stamp=None):
    return datetime.fromtimestamp(time.time() if stamp is None else stamp, TZ).date().isoformat()


def next_day(day):
    return (datetime.fromisoformat(day).date() + timedelta(days=1)).isoformat()


class Store:
    def __init__(self, directory):
        self.path = Path(directory) / 'behanc64' / 'state.sqlite3'
        self.lock = asyncio.Lock()
        self.db = None

    async def call(self, name, *args):
        async with self.lock:
            work = asyncio.create_task(asyncio.to_thread(getattr(self, '_' + name), *args))
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                # A cancelled handler cannot release the connection to another
                # thread while its transaction is still committing.
                while not work.done():
                    try:
                        await asyncio.shield(work)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not work.cancelled():
                    work.exception()
                raise

    def _open(self):
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise ValueError('symbolic reputation state refused')
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
        self.path.chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS votes(
          chat INTEGER, day TEXT, giver INTEGER, target INTEGER, update_id INTEGER,
          PRIMARY KEY(chat,day,giver), UNIQUE(chat,update_id));
        CREATE TABLE IF NOT EXISTS scores(
          chat INTEGER, user INTEGER, points INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(chat,user));
        CREATE TABLE IF NOT EXISTS grants(
          chat INTEGER, user INTEGER, state TEXT, first_day TEXT, last_review TEXT,
          failed_day TEXT, pending TEXT, since REAL, PRIMARY KEY(chat,user));
        CREATE TABLE IF NOT EXISTS events(
          chat INTEGER, key TEXT, day TEXT, PRIMARY KEY(chat,key));
        CREATE TABLE IF NOT EXISTS daily(
          chat INTEGER, user INTEGER, day TEXT, n INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(chat,user,day));
        CREATE TABLE IF NOT EXISTS coverage(
          chat INTEGER, day TEXT, complete INTEGER, PRIMARY KEY(chat,day));
        CREATE TABLE IF NOT EXISTS members(
          chat INTEGER, user INTEGER, username TEXT, name TEXT, seen REAL,
          PRIMARY KEY(chat,user));
        CREATE INDEX IF NOT EXISTS member_names ON members(chat,username COLLATE NOCASE);
        CREATE TABLE IF NOT EXISTS favorites(
          chat INTEGER, user INTEGER, url TEXT, title TEXT, artist TEXT,
          duration INTEGER, thumb TEXT, source TEXT, at REAL,
          PRIMARY KEY(chat,user,url));
        CREATE TABLE IF NOT EXISTS history(
          id INTEGER PRIMARY KEY, chat INTEGER, url TEXT, title TEXT, at REAL);
        CREATE TABLE IF NOT EXISTS away(
          chat INTEGER, user INTEGER, reason TEXT, at REAL, PRIMARY KEY(chat,user));
        ''')
        schema = self._meta('schema')
        if schema not in (None, '64'):
            raise ValueError('unsupported reputation schema')
        self._set_meta('schema', '64')

    def _close(self):
        if self.db:
            self.db.close()
            self.db = None

    def _meta(self, key):
        row = self.db.execute('SELECT v FROM meta WHERE k=?', (key,)).fetchone()
        return row['v'] if row else None

    def _set_meta(self, key, value):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (key, str(value)))

    def _member(self, chat, user, username, name):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO members VALUES(?,?,?,?,?)',
                            (chat, user, username or '', name[:120], time.time()))

    def _resolve(self, chat, username):
        rows = self.db.execute('SELECT user FROM members WHERE chat=? AND username=? COLLATE NOCASE ORDER BY seen DESC LIMIT 2',
                               (chat, username)).fetchall()
        return rows[0]['user'] if len(rows) == 1 else None

    def _vote(self, chat, day, giver, target, update_id):
        # The daily token belongs to the giver, across ALL targets in this group.
        self.db.execute('BEGIN IMMEDIATE')
        try:
            old = self.db.execute('SELECT target FROM votes WHERE chat=? AND day=? AND giver=?',
                                  (chat, day, giver)).fetchone()
            if old:
                self.db.rollback()
                return False, self._points(chat, target)
            self.db.execute('INSERT INTO votes VALUES(?,?,?,?,?)',
                            (chat, day, giver, target, update_id))
            self.db.execute('INSERT INTO scores VALUES(?,?,1) ON CONFLICT(chat,user) DO UPDATE SET points=points+1',
                            (chat, target))
            points = self._points(chat, target)
            self.db.commit()
            return True, points
        except sqlite3.IntegrityError:
            self.db.rollback()
            return False, self._points(chat, target)
        except BaseException:
            self.db.rollback()
            raise

    def _points(self, chat, user):
        row = self.db.execute('SELECT points FROM scores WHERE chat=? AND user=?', (chat, user)).fetchone()
        return int(row['points']) if row else 0

    def _top(self, chat):
        return [dict(r) for r in self.db.execute(
            'SELECT s.user,s.points,m.name FROM scores s LEFT JOIN members m ON s.chat=m.chat AND s.user=m.user WHERE s.chat=? ORDER BY s.points DESC,s.user LIMIT 10',
            (chat,))]

    def _count(self, chat, user, day, key):
        with self.db:
            cur = self.db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?)', (chat, key, day))
            if cur.rowcount:
                self.db.execute('INSERT INTO daily VALUES(?,?,?,1) ON CONFLICT(chat,user,day) DO UPDATE SET n=n+1',
                                (chat, user, day))
            return bool(cur.rowcount)

    def _daily(self, chat, user, day):
        row = self.db.execute('SELECT n FROM daily WHERE chat=? AND user=? AND day=?', (chat, user, day)).fetchone()
        return int(row['n']) if row else 0

    def _coverage(self, chat, day, complete=None):
        if complete is not None:
            with self.db:
                self.db.execute('INSERT INTO coverage VALUES(?,?,?) ON CONFLICT(chat,day) DO UPDATE SET complete=MIN(complete,excluded.complete)',
                                (chat, day, int(complete)))
        row = self.db.execute('SELECT complete FROM coverage WHERE chat=? AND day=?', (chat, day)).fetchone()
        return bool(row and row['complete'])

    def _grant(self, chat, user, state=None, **unused):
        row = self.db.execute('SELECT * FROM grants WHERE chat=? AND user=?', (chat, user)).fetchone()
        return dict(row) if row else None

    def _set_grant(self, chat, user, state, first_day='', last_review='', failed_day='', pending=''):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO grants VALUES(?,?,?,?,?,?,?,?)',
                (chat, user, state, first_day, last_review, failed_day, pending, time.time()))

    def _grants(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM grants')]

    def _history(self, chat, url=None, title=None):
        if url is not None:
            with self.db:
                self.db.execute('INSERT INTO history(chat,url,title,at) VALUES(?,?,?,?)',
                                (chat, url, title[:160], time.time()))
                self.db.execute('DELETE FROM history WHERE chat=? AND id NOT IN (SELECT id FROM history WHERE chat=? ORDER BY id DESC LIMIT 30)',
                                (chat, chat))
        return [dict(r) for r in self.db.execute('SELECT url,title FROM history WHERE chat=? ORDER BY id DESC LIMIT 10', (chat,))]

    def _favorite(self, chat, user, track):
        with self.db:
            exists = self.db.execute('SELECT 1 FROM favorites WHERE chat=? AND user=? AND url=?',
                                    (chat,user,track.url)).fetchone()
            if not exists and self.db.execute('SELECT COUNT(*) FROM favorites WHERE chat=? AND user=?', (chat, user)).fetchone()[0] >= 50:
                return False
            self.db.execute('INSERT OR REPLACE INTO favorites VALUES(?,?,?,?,?,?,?,?,?)',
                (chat, user, track.url, track.title[:160], track.artist[:110], track.duration,
                 track.thumbnail, track.source, time.time()))
        return True

    def _unfavorite(self, chat, user, url):
        with self.db:
            return bool(self.db.execute('DELETE FROM favorites WHERE chat=? AND user=? AND url=?',
                                       (chat,user,url)).rowcount)

    def _favorites(self, chat, user):
        return [dict(r) for r in self.db.execute('SELECT * FROM favorites WHERE chat=? AND user=? ORDER BY at DESC LIMIT 50', (chat, user))]

    def _afk(self, chat, user, reason=None):
        old = self.db.execute('SELECT reason,at FROM away WHERE chat=? AND user=?', (chat, user)).fetchone()
        if reason is not None:
            with self.db:
                if reason is False:
                    self.db.execute('DELETE FROM away WHERE chat=? AND user=?', (chat, user))
                else:
                    self.db.execute('INSERT OR REPLACE INTO away VALUES(?,?,?,?)',
                                    (chat, user, str(reason)[:180], time.time()))
        return dict(old) if old else None

    def _prune(self, today):
        cutoff = (datetime.fromisoformat(today) - timedelta(days=32)).date().isoformat()
        with self.db:
            self.db.execute('DELETE FROM events WHERE day<?', (cutoff,))
            self.db.execute('DELETE FROM daily WHERE day<?', (cutoff,))
            self.db.execute('DELETE FROM coverage WHERE day<?', (cutoff,))
            self.db.execute('DELETE FROM votes WHERE day<?', (cutoff,))
