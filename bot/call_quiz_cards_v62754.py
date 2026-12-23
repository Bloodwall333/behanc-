from __future__ import annotations

import asyncio
import io
import logging
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from telegram.ext import ApplicationHandlerStop, CommandHandler

LOG = logging.getLogger('media_guard.call_quiz_cards_v62754')
POLL_SECONDS = 60
GRACE_SECONDS = 150


def _clean(value, limit=140):
    text = ''.join(ch for ch in str(value or '') if ch.isprintable() and ch not in '\r\n\t')
    return text[:limit].strip()


def _weekday_name(value: str):
    table = {
        '0': 'Monday', '1': 'Tuesday', '2': 'Wednesday', '3': 'Thursday',
        '4': 'Friday', '5': 'Saturday', '6': 'Sunday'
    }
    return table.get(str(value), str(value))


def render_card(mode: str, payload: dict, avatar: bytes | None):
    # Presentation only (bot.ui.renders); StatsStore and all real queries unchanged.
    from .ui.renders import call_or_quiz
    return call_or_quiz(mode, payload, avatar)


class StatsStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure()

    def _db(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.execute('PRAGMA busy_timeout=10000')
        return conn

    def _ensure(self):
        with closing(self._db()) as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS profiles(
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(chat_id,user_id)
            );
            CREATE TABLE IF NOT EXISTS call_totals(
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                total_seconds INTEGER NOT NULL DEFAULT 0,
                last_seen REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(chat_id,user_id)
            );
            CREATE TABLE IF NOT EXISTS call_days(
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                weekday INTEGER NOT NULL,
                seconds INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(chat_id,user_id,weekday)
            );
            CREATE TABLE IF NOT EXISTS call_live(
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                last_seen REAL NOT NULL,
                PRIMARY KEY(chat_id,user_id)
            );
            ''')
            db.commit()

    def reset_live_presence(self):
        with closing(self._db()) as db:
            db.execute('DELETE FROM call_live')
            db.commit()

    def touch_profile(self, chat_id: int, user_id: int, name: str, username: str):
        with closing(self._db()) as db:
            db.execute('''INSERT INTO profiles(chat_id,user_id,name,username,updated_at)
                          VALUES(?,?,?,?,?)
                          ON CONFLICT(chat_id,user_id) DO UPDATE SET
                          name=CASE WHEN excluded.name='' THEN profiles.name ELSE excluded.name END,
                          username=CASE WHEN excluded.username='' THEN profiles.username ELSE excluded.username END,
                          updated_at=excluded.updated_at''',
                       (int(chat_id), int(user_id), _clean(name, 120), _clean(username, 120), time.time()))
            db.commit()

    def observe_participants(self, chat_id: int, participants: Iterable[dict], now: float | None = None,
                             self_id: int | None = None):
        now = float(now or time.time())
        pmap = {}
        for item in participants or ():
            uid = item.get('user_id')
            if not uid:
                continue
            pmap[int(uid)] = item
        pmap.pop(self_id, None)
        present = set(pmap)
        from datetime import datetime
        from zoneinfo import ZoneInfo
        weekday = datetime.fromtimestamp(now, ZoneInfo('America/Bahia')).weekday()
        with closing(self._db()) as db:
            if self_id:  # the bot's own call account is not a member to rank
                for table in ('call_totals', 'call_days', 'call_live'):
                    db.execute(f'DELETE FROM {table} WHERE chat_id=? AND user_id=?', (int(chat_id), int(self_id)))
            live_rows = {int(uid): float(last_seen) for uid, last_seen in db.execute(
                'SELECT user_id,last_seen FROM call_live WHERE chat_id=?', (int(chat_id),)
            ).fetchall()}
            for uid, info in pmap.items():
                name = info.get('name') or ''
                username = info.get('username') or ''
                db.execute('''INSERT INTO profiles(chat_id,user_id,name,username,updated_at)
                              VALUES(?,?,?,?,?)
                              ON CONFLICT(chat_id,user_id) DO UPDATE SET
                              name=CASE WHEN excluded.name='' THEN profiles.name ELSE excluded.name END,
                              username=CASE WHEN excluded.username='' THEN profiles.username ELSE excluded.username END,
                              updated_at=excluded.updated_at''',
                           (int(chat_id), uid, _clean(name, 120), _clean(username, 120), now))
                prev = live_rows.get(uid)
                delta = 0
                if prev is not None:
                    delta = max(0, min(int(now - prev), POLL_SECONDS * 3))
                db.execute('''INSERT INTO call_totals(chat_id,user_id,total_seconds,last_seen)
                              VALUES(?,?,?,?)
                              ON CONFLICT(chat_id,user_id) DO UPDATE SET
                              total_seconds=call_totals.total_seconds+excluded.total_seconds,
                              last_seen=excluded.last_seen''',
                           (int(chat_id), uid, delta, now))
                if delta:
                    db.execute('''INSERT INTO call_days(chat_id,user_id,weekday,seconds)
                                  VALUES(?,?,?,?)
                                  ON CONFLICT(chat_id,user_id,weekday) DO UPDATE SET
                                  seconds=call_days.seconds+excluded.seconds''',
                               (int(chat_id), uid, weekday, delta))
                db.execute('''INSERT INTO call_live(chat_id,user_id,last_seen) VALUES(?,?,?)
                              ON CONFLICT(chat_id,user_id) DO UPDATE SET last_seen=excluded.last_seen''',
                           (int(chat_id), uid, now))
            for uid in live_rows:
                if uid not in present:
                    db.execute('DELETE FROM call_live WHERE chat_id=? AND user_id=?', (int(chat_id), uid))
            db.commit()

    def call_stats(self, chat_id: int, user_id: int):
        with closing(self._db()) as db:
            row = db.execute('''SELECT p.name,p.username,COALESCE(t.total_seconds,0),t.last_seen
                                FROM profiles AS p
                                LEFT JOIN call_totals AS t ON t.chat_id=p.chat_id AND t.user_id=p.user_id
                                WHERE p.chat_id=? AND p.user_id=?''', (int(chat_id), int(user_id))).fetchone()
            if row is None:
                total_seconds = 0
                last_seen = 0
                name = ''
                username = ''
            else:
                name, username, total_seconds, last_seen = row
            pop = db.execute('SELECT COUNT(*) FROM call_totals WHERE chat_id=? AND total_seconds>0', (int(chat_id),)).fetchone()[0]
            total_seconds = int(total_seconds or 0)
            rank = None
            if pop and total_seconds > 0:
                rank = db.execute('''SELECT 1 + COUNT(*) FROM call_totals
                                     WHERE chat_id=? AND total_seconds>?''', (int(chat_id), total_seconds)).fetchone()[0]
            days = db.execute('''SELECT weekday,seconds FROM call_days WHERE chat_id=? AND user_id=?
                                 ORDER BY seconds DESC, weekday ASC LIMIT 3''', (int(chat_id), int(user_id))).fetchall()
        return {
            'name': name or '',
            'username': username or '',
            'total_seconds': total_seconds,
            'last_seen': float(last_seen or 0),
            'rank': int(rank) if rank else None,
            'population': int(pop or 0),
            'days': [(str(day), int(sec)) for day, sec in days],
        }


    def call_top(self, chat_id: int, limit: int = 10):
        with closing(self._db()) as db:
            return [(int(uid), int(sec)) for uid, sec in db.execute(
                '''SELECT user_id,total_seconds FROM call_totals WHERE chat_id=? AND total_seconds>0
                   ORDER BY total_seconds DESC, user_id LIMIT ?''', (int(chat_id), limit))]

    def names(self, chat_id: int, ids):
        with closing(self._db()) as db:
            rows = [db.execute('SELECT user_id,name,username FROM profiles WHERE chat_id=? AND user_id=?',
                               (int(chat_id), int(uid))).fetchone() for uid in ids]
        return {int(r[0]): r[1] or ('@' + r[2] if r[2] else '') for r in rows if r}


def quiz_top(path: Path, chat_id: int, limit: int = 10):
    if not Path(path).is_file():
        return []
    with closing(sqlite3.connect(str(path), timeout=3)) as db:
        return [tuple(map(int, row)) for row in db.execute(
            '''SELECT user_id,correct,incorrect FROM scores WHERE chat_id=? AND (correct+incorrect)>0
               ORDER BY correct DESC, incorrect ASC, user_id LIMIT ?''', (int(chat_id), limit))]


def resolve_username(gc_db_path: Path, chat_id: int, username: str):
    gc_db_path = Path(gc_db_path)
    if not gc_db_path.is_file():
        return None
    uri = 'file:' + gc_db_path.resolve().as_posix() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.execute('PRAGMA query_only=ON')
        try:
            row = db.execute('''SELECT user_id,name,username FROM gc_users
                                WHERE chat_id=? AND username=? COLLATE NOCASE
                                ORDER BY last_at DESC LIMIT 1''',
                             (int(chat_id), username.lstrip('@'))).fetchone()
        except sqlite3.OperationalError:
            return None
    if not row:
        return None
    return {'user_id': int(row[0]), 'name': row[1] or '', 'username': row[2] or ''}


def read_quiz_score(path: Path, chat_id: int, user_id: int):
    path = Path(path)
    if not path.is_file():
        return {'correct': 0, 'incorrect': 0, 'rank': None, 'population': 0}
    with closing(sqlite3.connect(str(path), timeout=3)) as db:
        # Both quiz engines create this table with the same columns. An unreadable
        # file must surface as an error, not as a card full of zeros.
        row = db.execute('SELECT correct,incorrect FROM scores WHERE chat_id=? AND user_id=?',
                         (int(chat_id), int(user_id))).fetchone() or (0, 0)
        correct, incorrect = map(int, row)
        pop = db.execute('SELECT COUNT(*) FROM scores WHERE chat_id=? AND (correct+incorrect)>0', (int(chat_id),)).fetchone()[0]
        rank = None
        if correct + incorrect:
            rank = db.execute('''SELECT 1 + COUNT(*) FROM scores
                                 WHERE chat_id=? AND (correct+incorrect)>0 AND (correct>? OR (correct=? AND incorrect<?))''',
                              (int(chat_id), correct, correct, incorrect)).fetchone()[0]
    return {'correct': correct, 'incorrect': incorrect, 'rank': rank, 'population': int(pop or 0)}


@dataclass
class Target:
    user_id: int
    name: str
    username: str


class CallQuizCards:
    def __init__(self, service):
        self.s = service
        self.data_path = service.config.data_dir / 'call_quiz_cards_v62754.sqlite3'
        self.quiz_db_path = service.config.data_dir / 'quiz_cognitive.sqlite3'
        self.gc_db_path = service.config.data_dir / 'gc' / 'messages.sqlite3'
        self.store = StatsStore(self.data_path)
        self.render_slots = asyncio.Semaphore(1)
        self._task = None
        self._last_sample = None
        self._monitor_error = ''
        self.store.reset_live_presence()
        self._task = asyncio.create_task(self.monitor_calls(), name='mg_call_quiz_cards_monitor')

    async def close(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def monitor_calls(self):
        await asyncio.sleep(8)
        while True:
            try:
                voice = getattr(self.s, 'voice', None)
                driver = getattr(voice, 'driver', None)
                if voice and driver and getattr(driver, 'alive', False):
                    sample = getattr(driver, 'participant_snapshot', None)
                    if isinstance(sample, dict):
                        generation = getattr(driver, '_generation', 0)
                        marker = (id(driver), generation, float(sample.get('timestamp') or 0))
                        if marker != self._last_sample and marker[2] > 0:
                            self._last_sample = marker
                            entries = sample.get('participants') or []
                            await asyncio.to_thread(self.store.observe_participants, voice.cfg.chat_id, entries, marker[2],
                                                    sample.get('self_id'))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if type(exc).__name__ != self._monitor_error:  # once per kind, not every 8 s
                    self._monitor_error = type(exc).__name__
                    LOG.warning('Call time was not saved', exc_info=True)
            await asyncio.sleep(8)

    async def remember(self, user):
        """Name of someone who voted: a poll answer is the only place it shows up."""
        from .group_isolation_v62836 import current_group
        await asyncio.to_thread(self.store.touch_profile, current_group(), user.id, user.full_name, user.username or '')

    async def _photo(self, user_id: int):
        from .native_avatar_v62881 import user_photo_from_service
        return await user_photo_from_service(self.s, user_id)

    async def _resolve_target(self, update, context) -> Target:
        msg = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if msg is None or user is None or chat is None:
            raise ValueError('Telegram context unavailable')
        args = getattr(context, 'args', None) or []
        if args:
            first = str(args[0]).strip()
            if first.startswith('@'):
                row = await asyncio.to_thread(resolve_username, self.gc_db_path, chat.id, first)
                if row:
                    return Target(int(row['user_id']), _clean(row['name'] or 'member', 120), _clean(row['username'] or '', 120))
                known = getattr(self.s, 'moderation_v625', None)
                row = await asyncio.to_thread(known._row, '''SELECT user_id,name,username FROM known
                    WHERE chat_id=? AND username=? COLLATE NOCASE ORDER BY last_seen DESC LIMIT 1''',
                    (chat.id, first[1:])) if known else None
                if row:
                    return Target(int(row['user_id']), _clean(row['name'], 120), _clean(row['username'], 120))
                raise ValueError("i haven't seen that @username here yet\n\nreply to one of their messages instead")
            if first.lstrip('-').isdigit():
                uid = int(first)
                return Target(uid, str(uid), '')
        if msg.reply_to_message and msg.reply_to_message.from_user:
            ru = msg.reply_to_message.from_user
            return Target(int(ru.id), _clean(ru.full_name or ru.first_name or 'member', 120), _clean(ru.username or '', 120))
        return Target(int(user.id), _clean(user.full_name or user.first_name or 'member', 120), _clean(user.username or '', 120))

    async def _send_card(self, update, raw: bytes, filename: str):
        msg = update.effective_message
        chat = update.effective_chat
        if msg is None or chat is None:
            return
        out = io.BytesIO(raw)
        out.name = filename
        options = {'chat_id': chat.id, 'photo': out, 'connect_timeout': 10, 'read_timeout': 35, 'write_timeout': 50}
        thread = getattr(msg, 'message_thread_id', None)
        if thread is not None:
            options['message_thread_id'] = thread
        await self.s.bot.send_photo(**options)

    async def _say(self, update, *parts):
        from .ui import text as T
        msg = update.effective_message
        await self.s.bot.send_message(chat_id=update.effective_chat.id, text=T.blocks(*parts), parse_mode='HTML',
                                      message_thread_id=getattr(msg, 'message_thread_id', None))

    async def _send_top(self, update, title, kicker, rows):
        """rows: [(user_id, value text)] as the shared ranking card."""
        from .ui.renders import ranking
        chat_id = update.effective_chat.id
        names = await asyncio.to_thread(self.store.names, chat_id, [uid for uid, _ in rows])
        photos = await asyncio.gather(*(self._photo(uid) for uid, _ in rows), return_exceptions=True)
        items = [dict(rank=i, name=names.get(uid) or str(uid), value=value,
                      avatar=None if isinstance(photo, BaseException) else photo)
                 for i, ((uid, value), photo) in enumerate(zip(rows, photos), 1)]
        async with self.render_slots:
            raw = await asyncio.to_thread(ranking, title, kicker, items)
        await self._send_card(update, raw, 'ranking.jpg')

    def _call_tracking_problem(self):
        """Why call time isn't being counted right now, or ''."""
        voice = getattr(self.s, 'voice', None)
        if voice is None or not voice.cfg.ready:
            return "call time isn't being counted: my call account isn't set up"
        driver = getattr(voice, 'driver', None)
        if driver is None or not getattr(driver, 'alive', False):
            return "call time isn't being counted rn: my call account is offline"
        if getattr(driver, 'participant_status', '') not in ('', 'ok', 'no_call'):
            return "call time isn't being counted rn: telegram isn't telling me who's in the call"
        return ''

    async def _run(self, update, context, card, top):
        """/cw and /qw: my card, @someone's card, or "top" for the group list."""
        chat = update.effective_chat
        if chat is None or chat.type not in ('group', 'supergroup'):
            return
        args = [a.lower() for a in getattr(context, 'args', None) or []]
        if args and args[0] in ('top', 'list'):
            await top(update)
            raise ApplicationHandlerStop()
        try:
            target = await self._resolve_target(update, context)
        except ValueError as exc:
            await self._say(update, str(exc))
            raise ApplicationHandlerStop()
        await asyncio.to_thread(self.store.touch_profile, chat.id, target.user_id, target.name, target.username)
        await card(update, target, 'u' if target.user_id == update.effective_user.id else target.name)
        raise ApplicationHandlerStop()

    async def command_qw(self, update, context):
        await self._run(update, context, self._quiz_card, self._quiz_top)

    async def command_cw(self, update, context):
        await self._run(update, context, self._call_card, self._call_top)

    async def _quiz_top(self, update):
        rows = await asyncio.to_thread(quiz_top, self.quiz_db_path, update.effective_chat.id)
        if not rows:
            return await self._say(update, 'nobody answered a quiz here yet', 'send /quiz and vote to open the ranking')
        await self._send_top(update, 'quiz', 'top 10 by correct answers',
                             [(uid, f'{good:,} of {good + bad:,} right') for uid, good, bad in rows])

    async def _call_top(self, update):
        from .ui.text import span
        rows = await asyncio.to_thread(self.store.call_top, update.effective_chat.id)
        problem = self._call_tracking_problem()
        if not rows:
            return await self._say(update, 'no call time saved in this group yet',
                                   problem or 'join the group call, i check who is there once a minute')
        await self._send_top(update, 'voice calls', 'top 10 by time in call', [(uid, span(sec)) for uid, sec in rows])

    async def _quiz_card(self, update, target, who):
        chat = update.effective_chat
        score = await asyncio.to_thread(read_quiz_score, self.quiz_db_path, chat.id, target.user_id)
        answered = score['correct'] + score['incorrect']
        if not answered:
            return await self._say(update, f"{who} didn't answer any quiz here yet",
                                   'only votes in quizzes i post here count, send /quiz to get one',
                                   'group ranking: /qw top' if score['population'] else None)
        avatar = await self._photo(target.user_id)
        payload = {
            'display_name': target.name,
            'username': target.username,
            'correct': score['correct'],
            'incorrect': score['incorrect'],
            'answered': answered,
            'accuracy_text': f"{100.0 * score['correct'] / answered:.1f}%",
            'rank': score['rank'],
            'population': score['population'],
        }
        async with self.render_slots:
            raw = await asyncio.to_thread(render_card, 'quiz', payload, avatar)
        await self._send_card(update, raw, 'quiz_ranking.jpg')

    async def _call_card(self, update, target, who):
        from .ui.text import span
        chat = update.effective_chat
        stats = await asyncio.to_thread(self.store.call_stats, chat.id, target.user_id)
        total_seconds = stats['total_seconds']
        if not total_seconds:
            just_in = stats['last_seen'] and time.time() - stats['last_seen'] < GRACE_SECONDS
            return await self._say(update, f'no call time saved for {who} yet',
                                   self._call_tracking_problem()
                                   or ('just joined the call, ask again in a couple of minutes' if just_in
                                       else 'join the group call, i check who is there once a minute'),
                                   'group ranking: /cw top' if stats['population'] else None)
        avatar = await self._photo(target.user_id)
        delta = max(0, int(time.time() - stats['last_seen']))
        if delta < GRACE_SECONDS:
            seen_text = 'In call now'
        elif delta < 3600:
            seen_text = f'{delta // 60} minutes ago'
        elif delta < 86400:
            seen_text = f'{delta // 3600} hours ago'
        else:
            seen_text = f'{delta // 86400} days ago'
        payload = {
            'display_name': target.name,
            'username': target.username or stats['username'],
            'rank': stats['rank'],
            'population': stats['population'],
            'hours_text': f'{total_seconds // 3600}h {total_seconds % 3600 // 60:02d}m',
            'days_text': ' · '.join(f'{_weekday_name(day)} {span(sec)}'
                                    for day, sec in stats['days'][:2]) or 'none observed',
            'last_seen_text': seen_text,
        }
        async with self.render_slots:
            raw = await asyncio.to_thread(render_card, 'call', payload, avatar)
        await self._send_card(update, raw, 'call_ranking.jpg')


def install(app, service):
    module = CallQuizCards(service)
    app.add_handler(CommandHandler('qw', module.command_qw), group=-1)
    app.add_handler(CommandHandler('cw', module.command_cw), group=-1)
    service.call_quiz_cards_v62754 = module
    return module
