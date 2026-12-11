"""BEHANC quiz-photo retention guard (6.27.59).

Only recognizes its own generated quiz image filename, records a durable
photo -> poll link, and defers /delc cleanup until voting has finished.
Does not change other media, question generation, rendering, or scoring.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import logging
import sqlite3
import time
from datetime import datetime
from contextlib import contextmanager
from pathlib import Path

LOG = logging.getLogger('media_guard.quiz_photo_guard')
_IN_FLIGHT = contextvars.ContextVar('mg_quiz_photo_v62759', default=None)
# Conservative bound for incomplete photo->poll chains. Telegram polls here last <= 1h.
_PREPARING_SECONDS = 3700
_FINISH_GRACE = 8


def _id(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _pos(args, kwargs, index, name):
    return kwargs.get(name, args[index] if len(args) > index else None)


def _quiz_stimulus(photo):
    # The v6.27.58.1 quiz engine assigns this filename ONLY to its exam stimulus.
    return str(getattr(photo, 'name', '')).rsplit('/', 1)[-1].lower() == 'quiz_prova.jpg'


class QuizPhotoGuard:
    def __init__(self, service):
        self.s = service
        self.path = Path(service.config.data_dir) / 'quiz_photo_guard_v62759.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._setup()

    @contextmanager
    def _db(self):
        con = sqlite3.connect(str(self.path), timeout=10)
        try:
            con.execute('PRAGMA busy_timeout=10000')
            yield con
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()

    def _setup(self):
        with self._db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS quiz_photo_guard (
                chat_id INTEGER NOT NULL,
                photo_message_id INTEGER NOT NULL,
                poll_message_id INTEGER,
                poll_id TEXT,
                state TEXT NOT NULL,
                protected_until REAL NOT NULL,
                original_due_at REAL,
                created_at REAL NOT NULL,
                PRIMARY KEY(chat_id, photo_message_id)
            )''')
            db.execute('''CREATE INDEX IF NOT EXISTS quiz_photo_guard_poll
                          ON quiz_photo_guard(chat_id,poll_message_id)''')
            db.execute('DELETE FROM quiz_photo_guard WHERE protected_until<?',
                       (time.time()-3*86400,))

    def _prepare(self, chat_id, photo_id):
        now = time.time()
        with self._db() as db:
            db.execute('''INSERT OR REPLACE INTO quiz_photo_guard
                          (chat_id,photo_message_id,poll_message_id,poll_id,state,
                           protected_until,original_due_at,created_at)
                          VALUES(?, ?, NULL, NULL, 'preparing', ?, NULL, ?)''',
                       (chat_id, photo_id, now+_PREPARING_SECONDS, now))

    async def prepare(self, chat_id, photo_id):
        await asyncio.to_thread(self._prepare, chat_id, photo_id)

    def _bind(self, chat_id, photo_id, poll_id, poll_message_id, finish_at):
        with self._db() as db:
            changed = db.execute('''UPDATE quiz_photo_guard SET
                poll_id=?, poll_message_id=?, state='active', protected_until=?
                WHERE chat_id=? AND photo_message_id=? AND state='preparing' ''',
                (poll_id, poll_message_id, finish_at, chat_id, photo_id)).rowcount
        return bool(changed)

    async def bind(self, chat_id, photo_id, poll_result, open_period):
        now = time.time()
        poll = getattr(poll_result, 'poll', None)
        close_date = getattr(poll, 'close_date', None)
        if isinstance(close_date, datetime):
            close_at = close_date.timestamp()
        elif isinstance(close_date, (int, float)):
            close_at = float(close_date)
        else:
            sent_at = getattr(poll_result, 'date', None)
            start_at = sent_at.timestamp() if isinstance(sent_at, datetime) else now
            # If an API response was delayed, use the later estimate to avoid
            # accidental deletion before Telegram has closed the poll.
            close_at = max(now, start_at) + max(5, min(3600, int(open_period or 300)))
        end_at = max(now, close_at) + _FINISH_GRACE
        await asyncio.to_thread(self._bind, chat_id, photo_id,
                                getattr(poll, 'id', None),
                                _id(getattr(poll_result, 'message_id', None)), end_at)
        LOG.info('Quiz image bound | chat=%s image=%s poll=%s protected_for=%ds',
                 chat_id, photo_id, getattr(poll, 'id', None), max(0, int(end_at-now)))

    def _release(self, chat_id, photo_id):
        with self._db() as db:
            db.execute('DELETE FROM quiz_photo_guard WHERE chat_id=? AND photo_message_id=? AND state=?',
                       (chat_id,photo_id,'preparing'))

    async def release(self, chat_id, photo_id):
        await asyncio.to_thread(self._release, chat_id, photo_id)

    def _deadline(self, chat_id, photo_id):
        with self._db() as db:
            return db.execute('''SELECT state,protected_until,original_due_at
                FROM quiz_photo_guard WHERE chat_id=? AND photo_message_id=?''',
                (chat_id,photo_id)).fetchone()

    async def defer_if_active(self, pending_row):
        """Called under the same per-chat lock as the original /delc delete_one.

        Do not delete a quiz photo when either its media or content deletion
        becomes due before the associated poll closes. Move only that row's
        due_at, so the media worker cannot busy-loop on the protected photo.
        """
        chat_id = _id(pending_row['chat_id'])
        photo_id = _id(pending_row['message_id'])
        if chat_id is None or photo_id is None:
            return False
        record = await asyncio.to_thread(self._deadline, chat_id, photo_id)
        if not record:
            return False
        state, until, stored_due = record
        if time.time() >= float(until):
            return False
        # Keep original due date, including the accelerated 'content' deletion
        # deadline resulting from a newer quiz replacing an older publication.
        due = float(pending_row['due_at'])
        if stored_due is None:
            await asyncio.to_thread(self._save_original_due,chat_id,photo_id,due)
        await self.s.db.execute('''UPDATE pending SET due_at=MAX(due_at,?)
            WHERE chat_id=? AND message_id=?''', (float(until), chat_id, photo_id))
        LOG.debug('Deferred quiz photo /delc | chat=%s message=%s until=%.0f state=%s',
                  chat_id, photo_id, until, state)
        return True

    def _save_original_due(self, chat_id, photo_id, due):
        with self._db() as db:
            db.execute('''UPDATE quiz_photo_guard SET original_due_at=?
                WHERE chat_id=? AND photo_message_id=? AND original_due_at IS NULL''',
                (due, chat_id, photo_id))

    def _close(self, chat_id, poll_message_id):
        now = time.time()
        with self._db() as db:
            found = db.execute('''SELECT photo_message_id,original_due_at
                FROM quiz_photo_guard WHERE chat_id=? AND poll_message_id=? AND state='active' ''',
                (chat_id,poll_message_id)).fetchall()
            db.execute('''UPDATE quiz_photo_guard SET state='closed', protected_until=?
                WHERE chat_id=? AND poll_message_id=? AND state='active' ''',
                (now+_FINISH_GRACE,chat_id,poll_message_id))
        return found

    async def close(self, chat_id, poll_message_id):
        rows = await asyncio.to_thread(self._close, chat_id, poll_message_id)
        # Restore the original time policy when a quiz was closed early.
        # Retain an 8-second grace before deletion for Bot API state propagation.
        for photo_id, original_due in rows:
            if original_due is not None:
                due = max(float(original_due), time.time()+_FINISH_GRACE)
                await self.s.db.execute('''UPDATE pending SET due_at=MIN(due_at,?)
                     WHERE chat_id=? AND message_id=?''', (due,chat_id,photo_id))
        return len(rows)


def install(service):
    if getattr(service, 'quiz_photo_guard_v62759', None):
        return service.quiz_photo_guard_v62759
    guard = QuizPhotoGuard(service)
    cls = type(service.bot)
    photo_orig = getattr(cls, 'send_photo', None)
    poll_orig = getattr(cls, 'send_poll', None)
    if not (inspect.iscoroutinefunction(photo_orig) and inspect.iscoroutinefunction(poll_orig)):
        raise RuntimeError('Telegram bot send_photo/send_poll async methods are required')
    if getattr(photo_orig,'__mg_quiz_photo_v62759__',False):
        raise RuntimeError('Quiz photo guard already installed for another bot instance')

    @functools.wraps(photo_orig)
    async def guarded_photo(bot,*args,**kwargs):
        response = await photo_orig(bot,*args,**kwargs)
        if bot is service.bot and _quiz_stimulus(_pos(args,kwargs,1,'photo')):
            chat_id=_id(getattr(getattr(response,'chat',None),'id',None))
            mid=_id(getattr(response,'message_id',None))
            if chat_id is not None and mid is not None:
                try:
                    await guard.prepare(chat_id,mid)
                    _IN_FLIGHT.set((chat_id,mid))
                except Exception:
                    LOG.exception('Quiz photo guard registration failed | chat=%s message=%s',chat_id,mid)
        return response
    guarded_photo.__mg_quiz_photo_v62759__=True

    @functools.wraps(poll_orig)
    async def guarded_poll(bot,*args,**kwargs):
        active = _IN_FLIGHT.get() if bot is service.bot else None
        chat_id = _id(_pos(args,kwargs,0,'chat_id'))
        is_quiz = kwargs.get('type') == 'quiz'
        try:
            response = await poll_orig(bot,*args,**kwargs)
        except BaseException as exc:
            # For timeouts / NetworkError the server MAY have published the poll.
            # Keep the provisional lock until its conservative expiry instead
            # of prematurely deleting a still-active quiz image.
            if (active and chat_id == active[0] and is_quiz and
                    type(exc).__name__ == 'BadRequest'):
                try:
                    await guard.release(active[0],active[1])
                except Exception:
                    LOG.exception('Quiz photo guard release failed')
            raise
        else:
            if active and chat_id == active[0] and is_quiz:
                try:
                    await guard.bind(active[0],active[1],response,kwargs.get('open_period'))
                except Exception:
                    # The API may have successfully sent the poll. Never retry
                    # the publication on a tracking failure.
                    LOG.exception('Quiz photo guard binding failed after a published poll')
            return response
        finally:
            if bot is service.bot:
                _IN_FLIGHT.set(None)
    guarded_poll.__mg_quiz_photo_v62759__=True

    stop_orig = getattr(cls,'stop_poll',None)
    if inspect.iscoroutinefunction(stop_orig):
        @functools.wraps(stop_orig)
        async def guarded_stop(bot,*args,**kwargs):
            response = await stop_orig(bot,*args,**kwargs)
            if bot is service.bot and getattr(response,'is_closed',False):
                chat_id=_id(_pos(args,kwargs,0,'chat_id'))
                mid=_id(_pos(args,kwargs,1,'message_id'))
                if chat_id is not None and mid is not None:
                    try:
                        await guard.close(chat_id,mid)
                    except Exception:
                        LOG.exception('Quiz photo guard poll close update failed')
            return response
        guarded_stop.__mg_quiz_photo_v62759__=True
        setattr(cls,'stop_poll',guarded_stop)

    setattr(cls,'send_photo',guarded_photo)
    setattr(cls,'send_poll',guarded_poll)
    service.quiz_photo_guard_v62759=guard
    LOG.info('Quiz photo guard installed | linked polls survive restart')
    return guard
