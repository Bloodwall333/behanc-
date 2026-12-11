"""Atomic publication replacement and persistent cleanup of every old message."""
import json
import time
import logging

class Publications:
    def __init__(self, service):
        self.s = service

    async def commit(self, chat_id, kind, ids, key, *, pin_id=None, priority=False):
        db, now = self.s.db, time.time()
        async with db.lock:
            try:
                await db.conn.execute('BEGIN IMMEDIATE')
                cur = await db.conn.execute('SELECT * FROM publication_state WHERE chat_id=? AND kind=?', (chat_id, kind))
                old = await cur.fetchone()
                old_ids = json.loads(old['message_ids']) if old else []
                old_at = old['sent_at'] if old else now
                if kind == 'news':
                    cur = await db.conn.execute('SELECT * FROM news_state WHERE chat_id=?', (chat_id,))
                    legacy = await cur.fetchone()
                    if legacy and legacy['message_id'] not in old_ids:
                        old_ids.append(legacy['message_id'])
                        old_at = min(old_at, legacy['sent_at'] or now)
                    await db.conn.execute('INSERT INTO news_state(chat_id,message_id,article_key,sent_at,pin_wanted) VALUES(?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET message_id=excluded.message_id,article_key=excluded.article_key,sent_at=excluded.sent_at,pinned=0,pin_wanted=excluded.pin_wanted', (chat_id, pin_id or ids[-1], key, now, int(priority)))
                    await db.conn.execute('INSERT OR REPLACE INTO news_seen VALUES(?,?,?)', (chat_id,key,now))
                await db.conn.execute('INSERT INTO publication_state VALUES(?,?,?,?,?) ON CONFLICT(chat_id,kind) DO UPDATE SET message_ids=excluded.message_ids,content_key=excluded.content_key,sent_at=excluded.sent_at', (chat_id,kind,json.dumps(ids),key,now))
                await db.conn.execute('INSERT OR REPLACE INTO content_seen VALUES(?,?,?,?)', (chat_id,kind,key,now))
                for mid in old_ids:
                    if mid not in ids:
                        await db.conn.execute("INSERT INTO pending(chat_id,message_id,media_type,created_at,due_at,kind) VALUES(?,?,?,?,?,'content') ON CONFLICT(chat_id,message_id) DO UPDATE SET due_at=MIN(pending.due_at,excluded.due_at),next_attempt=0", (chat_id,mid,kind,old_at,now))
                # Keep current bot posts below Telegram's 48-hour deletion deadline even while disabled.
                for mid in ids:
                    await db.conn.execute("INSERT OR IGNORE INTO pending(chat_id,message_id,media_type,created_at,due_at,kind) VALUES(?,?,?,?,?,'content')", (chat_id,mid,kind,now,now+47*3600))
                await db.conn.commit()
            except BaseException:
                await db.conn.rollback()
                raise
        logging.getLogger('media_guard').info('Publicação enviada | módulo=%s | grupo=%s | mensagens=%s', kind, chat_id, ','.join(map(str,ids)))
        # MG_BEHANC_QUIZ_v62760 | /quiz replaces the previous poll AND accompanying photo.
        # Called only after committing new publication_state. For network
        # errors, normal pending queue retries deletion of the prior pair.
        if kind == 'quiz' and old_ids:
            from .quiz_replacement_v62760 import schedule_replacement_cleanup
            try:
                schedule_replacement_cleanup(self.s,chat_id,[mid for mid in old_ids if mid not in ids])
            except Exception:
                logging.getLogger('media_guard.quiz_replacement_v62760').exception(
                    'Quiz published; old pair cleanup scheduling failed, pending queue retained')

    async def rollback_sent(self, chat_id, ids):
        for mid in ids:
            await self.s.db.enqueue(chat_id, mid, 'content', time.time(), time.time(), kind='content')
        # The cleanup worker retries removals; the previous publication remains intact.

    async def seen(self, chat_id, kind):
        rows = await self.s.db.query('SELECT content_key FROM content_seen WHERE chat_id=? AND kind=? AND seen_at>?', (chat_id,kind,time.time()-30*86400))
        return {r['content_key'] for r in rows}
