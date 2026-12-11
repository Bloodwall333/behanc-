"""Persistent, non-financial DM WebApp URL reconciliation for rotating Chess tunnels."""
import sqlite3
from contextlib import contextmanager
import time
from pathlib import Path

class LinkRegistry:
    def __init__(self,path):self.path=Path(path)
    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        c=sqlite3.connect(str(self.path),timeout=8)
        c.row_factory=sqlite3.Row
        c.execute('PRAGMA busy_timeout=5000')
        try:
            yield c
        finally:
            c.close()
    def init(self):
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS mgmini_dm_urls (
                user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                match_id TEXT NOT NULL, public_url TEXT NOT NULL, expiry REAL NOT NULL,
                PRIMARY KEY(user_id,message_id))""")
            db.execute('CREATE INDEX IF NOT EXISTS mgmini_dm_expiry ON mgmini_dm_urls(expiry)')
            db.commit()
    def add(self,uid,msgid,mid,url,expires):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO mgmini_dm_urls VALUES(?,?,?,?,?)',
                       (uid,msgid,mid,url,expires))
            db.commit()
    def pending(self,url,limit=20):
        with self.connect() as db:
            db.execute('DELETE FROM mgmini_dm_urls WHERE expiry<?',(time.time(),))
            data=[dict(x) for x in db.execute('SELECT * FROM mgmini_dm_urls WHERE expiry>? AND public_url<>? ORDER BY expiry LIMIT ?',
                                            (time.time(),url,min(limit,50)))]
            db.commit()
            return data
    def mark(self,uid,msgid,url):
        with self.connect() as db:
            db.execute('UPDATE mgmini_dm_urls SET public_url=? WHERE user_id=? AND message_id=?',(url,uid,msgid))
            db.commit()
    def forget(self,uid,msgid):
        with self.connect() as db:
            db.execute('DELETE FROM mgmini_dm_urls WHERE user_id=? AND message_id=?',(uid,msgid))
            db.commit()
