"""Per-match Chess notices with a SQLite outbox and strictly room-scoped cleanup.

No global 'last message' variable: old chess messages are deleted ONLY for the
same room after a new confirmed replacement message was sent successfully.
Network ambiguity never triggers an automatic duplicate send.
"""
from __future__ import annotations
import asyncio
import logging
import time
from collections import defaultdict
from pathlib import Path

import aiosqlite
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

LOG=logging.getLogger('media_guard.chess_notices_v62771')

class ChessNotices:
    def __init__(self,feature):
        self.feature=feature
        self.path=Path(feature.store.path)
        self.db=None
        self._ready_lock=asyncio.Lock()
        self._db_lock=asyncio.Lock()
        self._locks=defaultdict(asyncio.Lock)
        self._tasks={}
        self._reschedule=set()
        self._cleanup_tasks=set()
        self._send_limit=asyncio.Semaphore(4)
        self._closed=False

    async def ready(self):
        if self.db:return
        async with self._ready_lock:
            if self.db:return
            await self.feature.store.ready()
            if self.path.is_symlink():raise RuntimeError('Untrusted chess database path')
            conn=await aiosqlite.connect(str(self.path),timeout=12)
            await conn.execute('PRAGMA busy_timeout=8000')
            await conn.execute('PRAGMA journal_mode=WAL')
            await conn.execute('''CREATE TABLE IF NOT EXISTS chess_notice_current_v62771(
                room TEXT PRIMARY KEY,chat INTEGER NOT NULL,message_id INTEGER NOT NULL,
                thread INTEGER,revision INTEGER NOT NULL,updated REAL NOT NULL)''')
            await conn.execute('''CREATE TABLE IF NOT EXISTS chess_notice_outbox_v62771(
                room TEXT PRIMARY KEY,chat INTEGER NOT NULL,thread INTEGER,
                revision INTEGER NOT NULL,phase TEXT NOT NULL,body TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,due REAL NOT NULL,
                uncertain INTEGER NOT NULL DEFAULT 0)''')
            await conn.execute('''CREATE TABLE IF NOT EXISTS chess_notice_delete_v62771(
                room TEXT NOT NULL,chat INTEGER NOT NULL,message_id INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,due REAL NOT NULL,
                PRIMARY KEY(room,message_id))''')
            await conn.execute('CREATE INDEX IF NOT EXISTS chess_notice_due_v62771 ON chess_notice_outbox_v62771(due)')
            await conn.execute('CREATE INDEX IF NOT EXISTS chess_notice_delete_due_v62771 ON chess_notice_delete_v62771(due)')
            await conn.commit()
            self.db=conn

    async def current(self,room):
        await self.ready()
        async with self._db_lock:
            async with self.db.execute('SELECT chat,message_id,thread,revision FROM chess_notice_current_v62771 WHERE room=?',(room,)) as cur:
                row=await cur.fetchone()
        return dict(zip(('chat_id','message_id','thread_id','revision'),row)) if row else None

    async def record_initial(self,game,message_id):
        """Record only a confirmed Telegram message, never a guessed ID."""
        await self.ready()
        room=game['id'];chat=int(game['chat_id']);mid=int(message_id)
        if mid<=0:raise ValueError('Invalid chess message id')
        async with self._db_lock:
            await self.db.execute('''INSERT OR IGNORE INTO chess_notice_current_v62771
                (room,chat,message_id,thread,revision,updated) VALUES(?,?,?,?,?,?)''',
                (room,chat,mid,game.get('thread_id'),int(game['version']),time.time()))
            await self.db.commit()

    @staticmethod
    def phase(game):
        if game.get('result'):return 'final'
        if game.get('mode')=='pvp' and game.get('black_id') is None:return 'waiting'
        if game.get('mode')=='pvp' and game.get('black_id') is not None:return 'accepted'
        return 'other'

    async def enqueue(self,game,text):
        """Commit notification intent before returning API response."""
        await self.ready()
        room=game['id'];revision=int(game['version']);phase=self.phase(game)
        async with self._db_lock:
            await self.db.execute('''INSERT INTO chess_notice_outbox_v62771
                (room,chat,thread,revision,phase,body,attempts,due,uncertain)
                VALUES(?,?,?,?,?,?,0,?,0)
                ON CONFLICT(room) DO UPDATE SET
                  chat=excluded.chat,thread=excluded.thread,revision=excluded.revision,
                  phase=excluded.phase,body=excluded.body,attempts=0,due=excluded.due,uncertain=0
                WHERE excluded.revision >= chess_notice_outbox_v62771.revision''',
                (room,int(game['chat_id']),game.get('thread_id'),revision,phase,text,time.time()))
            await self.db.commit()
        self.kick(room)

    def kick(self,room):
        if self._closed:return
        task=self._tasks.get(room)
        if task and not task.done():
            self._reschedule.add(room)
            return
        task=asyncio.create_task(self._process(room),name='chess-notice-'+room)
        self._tasks[room]=task
        task.add_done_callback(lambda t,key=room:self._finished(key,t))

    def _finished(self,room,task):
        if self._tasks.get(room) is task:self._tasks.pop(room,None)
        if room in self._reschedule:
            self._reschedule.discard(room)
            self.kick(room)
        if not task.cancelled() and task.exception():
            LOG.error('Chess notice worker crashed | room=%s',room,exc_info=task.exception())

    async def _job(self,room):
        async with self._db_lock:
            async with self.db.execute('''SELECT chat,thread,revision,phase,body,attempts,due,uncertain
                FROM chess_notice_outbox_v62771 WHERE room=?''',(room,)) as cur:
                return await cur.fetchone()

    async def _process(self,room):
        await self.ready()
        async with self._locks[room]:
            for _ in range(6):
                job=await self._job(room)
                if not job:return
                chat,thread,revision,phase,body,attempts,due,uncertain=job
                if uncertain or due>time.time():return
                current_game=await self.feature.store.get(room)
                if not current_game:
                    await self._drop(room,revision);return
                # A waiting-room announcement is obsolete once an invite is accepted.
                if ((phase=='waiting' and current_game.get('black_id') is not None)
                    or (phase!='final' and current_game.get('result'))):
                    await self._drop(room,revision);continue
                try:
                    async with self._send_limit:
                        posted=await self.feature.bot.send_message(
                            chat,body,parse_mode='HTML',message_thread_id=thread,
                            reply_markup=self.feature.open_button(room))
                except (TimedOut,NetworkError) as exc:
                    # Delivery is uncertain: retrying can duplicate a group message.
                    await self._mark_uncertain(room,revision)
                    LOG.warning('Chess notice send uncertain (no resend) | room=%s kind=%s',room,type(exc).__name__)
                    return
                except RetryAfter as exc:
                    await self._retry(room,revision,attempts,float(getattr(exc,'retry_after',3))+0.5)
                    return
                except Exception as exc:
                    await self._retry(room,revision,attempts,min(90,2**min(attempts+1,6)))
                    LOG.warning('Chess notice send failed | room=%s kind=%s',room,type(exc).__name__)
                    return
                mid=int(posted.message_id)
                if mid<=0:
                    await self._mark_uncertain(room,revision);return
                # Transactionally replace ONLY this room's previous group notification.
                async with self._db_lock:
                    async with self.db.execute('SELECT chat,message_id FROM chess_notice_current_v62771 WHERE room=?',(room,)) as cur:
                        old=await cur.fetchone()
                    await self.db.execute('''INSERT INTO chess_notice_current_v62771
                       (room,chat,message_id,thread,revision,updated) VALUES(?,?,?,?,?,?)
                       ON CONFLICT(room) DO UPDATE SET chat=excluded.chat,message_id=excluded.message_id,
                           thread=excluded.thread,revision=excluded.revision,updated=excluded.updated''',
                           (room,chat,mid,thread,revision,time.time()))
                    if old and old!=(chat,mid):
                        await self.db.execute('''INSERT OR IGNORE INTO chess_notice_delete_v62771
                            (room,chat,message_id,attempts,due) VALUES(?,?,?,0,?)''',(room,old[0],old[1],time.time()))
                    await self.db.execute('DELETE FROM chess_notice_outbox_v62771 WHERE room=? AND revision=?',(room,revision))
                    await self.db.commit()
                LOG.info('Chess notice replaced | room=%s phase=%s',room,phase)
                # Cleanup runs independently; new game state already committed.
                cleaner=asyncio.create_task(self.remove_old(room),name='chess-clean-'+room)
                self._cleanup_tasks.add(cleaner)
                cleaner.add_done_callback(self._cleanup_tasks.discard)
            # A newer revision may have arrived while sending another notice.

    async def _drop(self,room,revision):
        async with self._db_lock:
            await self.db.execute('DELETE FROM chess_notice_outbox_v62771 WHERE room=? AND revision=?',(room,revision))
            await self.db.commit()

    async def _retry(self,room,revision,attempts,delay):
        async with self._db_lock:
            if attempts>=4:
                await self.db.execute('DELETE FROM chess_notice_outbox_v62771 WHERE room=? AND revision=?',(room,revision))
            else:
                await self.db.execute('''UPDATE chess_notice_outbox_v62771
                  SET attempts=attempts+1,due=? WHERE room=? AND revision=?''',(time.time()+max(delay,1),room,revision))
            await self.db.commit()

    async def _mark_uncertain(self,room,revision):
        async with self._db_lock:
            await self.db.execute('UPDATE chess_notice_outbox_v62771 SET uncertain=1 WHERE room=? AND revision=?',(room,revision))
            await self.db.commit()

    async def remove_old(self,room=None):
        await self.ready()
        async with self._db_lock:
            if room:
                query='SELECT room,chat,message_id,attempts FROM chess_notice_delete_v62771 WHERE room=? AND due<=? LIMIT 20'
                params=(room,time.time())
            else:
                query='SELECT room,chat,message_id,attempts FROM chess_notice_delete_v62771 WHERE due<=? LIMIT 30'
                params=(time.time(),)
            async with self.db.execute(query,params) as cur:rows=await cur.fetchall()
        for key,chat,mid,attempts in rows:
            succeeded=False
            try:
                await self.feature.bot.delete_message(chat_id=chat,message_id=mid)
                succeeded=True
            except BadRequest as exc:
                # Already-deleted group messages cannot remain in retry queue.
                message=str(exc).lower()
                if any(x in message for x in ('message to delete not found','message not found','message_id_invalid')):
                    succeeded=True
            except (TimedOut,NetworkError):pass
            except Exception as exc:
                LOG.debug('Chess notice cleanup deferred | room=%s type=%s',key,type(exc).__name__)
            async with self._db_lock:
                if succeeded or attempts>=8:
                    await self.db.execute('DELETE FROM chess_notice_delete_v62771 WHERE room=? AND message_id=?',(key,mid))
                else:
                    await self.db.execute('''UPDATE chess_notice_delete_v62771
                      SET attempts=attempts+1,due=? WHERE room=? AND message_id=?''',
                      (time.time()+min(900,2**min(attempts+1,9)),key,mid))
                await self.db.commit()

    async def flush_due(self):
        if self._closed:return
        await self.ready()
        async with self._db_lock:
            async with self.db.execute('''SELECT room FROM chess_notice_outbox_v62771
                WHERE due<=? AND uncertain=0 LIMIT 30''',(time.time(),)) as cur:rows=await cur.fetchall()
        for (room,) in rows:self.kick(room)
        await self.remove_old()

    async def tick(self,context):
        try:await self.flush_due()
        except Exception:LOG.exception('Chess notice maintenance failed')

    async def close(self):
        self._closed=True
        tasks=list(self._tasks.values())+list(self._cleanup_tasks)
        for task in tasks:task.cancel()
        if tasks:await asyncio.gather(*tasks,return_exceptions=True)
        if self.db:await self.db.close();self.db=None
