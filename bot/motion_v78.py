"""/rewind (motion video of the last 14 days), /compare (head to head) and /hours (activity clock).

Data comes read-only from the XP database (same helpers as insights_v77). Renders run in a
thread; /replay renders one video at a time per group, with a cooldown.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import tempfile
import time

from telegram.ext import CommandHandler

from .insights_v77 import (TZ, _db, _ensure_index, _group_photo, _in_group, _local, _reply, _rows, _send,
                           _user_photo, streaks)

LOG = logging.getLogger(__name__)
REPLAY_COOLDOWN = int(os.environ.get('BEHANC_REPLAY_COOLDOWN', '120'))
DAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')


# ------------------------------------------------------------------- data


def _day_index(ts, first):
    return (_local(ts).date() - first).days


async def replay_data(db, chat_id, now=None):
    await _ensure_index(db)
    now = now or time.time()
    today = _local(now).date()
    first = today - dt.timedelta(days=13)
    start = int(dt.datetime.combine(first, dt.time(), TZ).timestamp())
    days = [0] * 14
    for h, n in await _rows(db, 'SELECT received_at/3600, COUNT(*) FROM xp_events WHERE chat_id=? AND accepted=1 '
                                'AND received_at>=? GROUP BY 1', (chat_id, start)):
        i = _day_index(int(h) * 3600, first)
        if 0 <= i < 14:
            days[i] += int(n)
    top = await _rows(db, '''SELECT e.user_id, COUNT(*) AS n, u.name, u.username FROM xp_events e
        LEFT JOIN xp_users u ON u.chat_id=e.chat_id AND u.user_id=e.user_id
        WHERE e.chat_id=? AND e.accepted=1 AND e.received_at>=? GROUP BY e.user_id ORDER BY n DESC LIMIT 5''',
                      (chat_id, start))
    members = []
    for uid, _, name, username in top:
        series = [0] * 14
        for h, n in await _rows(db, 'SELECT received_at/3600, COUNT(*) FROM xp_events WHERE chat_id=? AND user_id=? '
                                    'AND accepted=1 AND received_at>=? GROUP BY 1', (chat_id, uid, start)):
            i = _day_index(int(h) * 3600, first)
            if 0 <= i < 14:
                series[i] += int(n)
        members.append(dict(user_id=uid, name=name, username=username, series=series))
    active = await _rows(db, 'SELECT COUNT(DISTINCT user_id) FROM xp_events WHERE chat_id=? AND accepted=1 '
                             'AND received_at>=?', (chat_id, start))
    dates = [first + dt.timedelta(days=i) for i in range(14)]
    labels = [f'{d:%b} {d.day}'.lower() if i == 0 or d.day == 1 else str(d.day) for i, d in enumerate(dates)]
    labels[-1] = 'today'
    return dict(days=days, day_labels=labels, day_names=[f'{d:%b} {d.day}'.lower() for d in dates],
                range_label=f'{first:%b} {first.day} – {today:%b} {today.day}'.lower(),
                active=int(active[0][0]), members=members)


async def _user_hours(db, chat_id, uid, since):
    await _ensure_index(db)
    rows = await _rows(db, 'SELECT received_at/3600, COUNT(*) FROM xp_events WHERE chat_id=? AND user_id=? '
                           'AND accepted=1 AND received_at>=? GROUP BY 1', (chat_id, uid, int(since)))
    return {int(h) * 3600: int(n) for h, n in rows}


async def hours_data(db, chat_id, uid, now=None):
    now = now or time.time()
    per = await _user_hours(db, chat_id, uid, now - 30 * 86400)
    hours = [0] * 24
    week = [0] * 7
    days = set()
    for ts, n in per.items():
        lt = _local(ts)
        hours[lt.hour] += n
        week[lt.weekday()] += n
        days.add(lt.date())
    total = sum(hours)
    return dict(hours=hours, total=total, night_pct=round(100 * sum(hours[:6]) / total) if total else 0,
                top_day=DAYS[max(range(7), key=lambda i: week[i])] if total else '—', days_active=len(days))


async def compare_side(db, chat_id, uid, name, username, now=None):
    now = now or time.time()
    per = await _user_hours(db, chat_id, uid, now - 30 * 86400)
    hours = [0] * 24
    for ts, n in per.items():
        hours[_local(ts).hour] += n
    m30 = sum(per.values())
    m7 = sum(n for ts, n in per.items() if ts + 3600 > now - 7 * 86400)
    daily = await _rows(db, 'SELECT day FROM xp_daily WHERE chat_id=? AND user_id=? AND messages>0', (chat_id, uid))
    cur, best, recent = streaks([r[0] for r in daily])
    xp = await _rows(db, 'SELECT xp, name, username FROM xp_users WHERE chat_id=? AND user_id=?', (chat_id, uid))
    row = xp[0] if xp else (0, None, None)
    return dict(name=name or row[1], username=username or row[2], m30=m30, m7=m7, days30=recent, streak=cur,
                best=best, xp=int(row[0] or 0),
                peak_hour=f'{max(range(24), key=lambda h: hours[h]):02d}:00' if m30 else '—')


# --------------------------------------------------------------- handlers


async def _edit(holder, text):
    try:
        await holder.edit_text(text)
    except Exception:
        pass


def _reason(exc):
    text = str(exc).strip() or type(exc).__name__
    return text.splitlines()[0][:160]


async def _send_video(msg, path):
    """Try animation, then video, then document; log each Telegram refusal with its text."""
    opts = dict(read_timeout=90, write_timeout=90, connect_timeout=15, pool_timeout=15,
                allow_sending_without_reply=True)
    last = None
    for method, extra in (('reply_animation', {}), ('reply_video', {'supports_streaming': True}),
                          ('reply_document', {})):
        try:
            with open(path, 'rb') as fh:
                return await getattr(msg, method)(fh, filename='rewind.mp4', **extra, **opts)
        except Exception as exc:
            if type(exc).__name__ not in ('BadRequest', 'NetworkError', 'TimedOut'):
                raise
            LOG.warning('/rewind %s refused | %s: %s', method, type(exc).__name__, str(exc)[:200])
            last = exc
    raise last


def install(app, service):
    from .ui import duel, motion
    sem = asyncio.Semaphore(2)
    video_busy: set[int] = set()
    last_video: dict[int, float] = {}

    async def render(fn, *args):
        async with sem:
            return await asyncio.to_thread(fn, *args)

    def target(update):
        msg = update.effective_message
        reply = getattr(msg, 'reply_to_message', None)
        if reply and reply.from_user and not reply.from_user.is_bot:
            return reply.from_user
        return update.effective_user

    async def replay(update, context):
        if not _in_group(update):
            return await _reply(update, 'use /rewind inside a group')
        chat = update.effective_chat
        wait = int(last_video.get(chat.id, 0) + REPLAY_COOLDOWN - time.monotonic())
        if chat.id in video_busy:
            return await _reply(update, 'a rewind is already rendering for this group')
        if wait > 0:
            return await _reply(update, f'rewind was just made · try again in {wait}s')
        video_busy.add(chat.id)
        path = None
        try:
            db = _db(service)
            data = await replay_data(db, chat.id)
            if not sum(data['days']):
                return await _reply(update, 'no messages in the last 14 days yet')
            photos = await asyncio.gather(_group_photo(context.bot, chat.id),
                                          *(_user_photo(service, m['user_id']) for m in data['members']))
            fd, path = tempfile.mkstemp(prefix='behanc-replay-', suffix='.mp4')
            os.close(fd)
            started = time.monotonic()
            msg = update.effective_message
            from .ui.loading import HOLDERS, _key
            holder = HOLDERS.get(_key(msg))
            loop = asyncio.get_running_loop()
            shown = {'t': 0.0}

            def progress(p):
                now = time.monotonic()
                if holder is None or now - shown['t'] < 3:
                    return
                shown['t'] = now
                asyncio.run_coroutine_threadsafe(_edit(holder, f'Rendering… {int(p * 100)}%'), loop)

            async with sem:
                await asyncio.to_thread(motion.render_replay, chat.title or 'group', data, photos[0], photos[1:], path,
                                        None, None, progress)
            LOG.info('/rewind rendered | group=%s | seconds=%.1f | bytes=%d', chat.id, time.monotonic() - started,
                     os.path.getsize(path))
            if holder is not None:
                await _edit(holder, 'Uploading…')
            await _send_video(msg, path)
            last_video[chat.id] = time.monotonic()
        except Exception as exc:
            LOG.warning('/rewind failed | cause=%s | %s', type(exc).__name__, str(exc)[:300])
            await _reply(update, f'Rewind failed: {_reason(exc)}')
        finally:
            video_busy.discard(chat.id)
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    async def hours(update, context):
        if not _in_group(update):
            return await _reply(update, 'use /hours inside a group')
        try:
            user = target(update)
            data, photo = await asyncio.gather(hours_data(_db(service), update.effective_chat.id, user.id),
                                               _user_photo(service, user.id))
            await _send(update, context, await render(duel.hours, user.full_name, user.username, data, photo), 'hours.jpg')
        except Exception as exc:
            LOG.warning('/hours failed | cause=%s', type(exc).__name__)
            await _reply(update, 'activity clock is not available right now')

    async def compare(update, context):
        if not _in_group(update):
            return await _reply(update, 'use /compare inside a group')
        chat = update.effective_chat
        me = update.effective_user
        other = None
        try:
            db = _db(service)
            arg = (context.args or [''])[0].lstrip('@')
            reply = getattr(update.effective_message, 'reply_to_message', None)
            if reply and reply.from_user and not reply.from_user.is_bot and reply.from_user.id != me.id:
                u = reply.from_user
                other = (u.id, u.full_name, u.username)
            elif arg:
                rows = await _rows(db, 'SELECT user_id, name, username FROM xp_users WHERE chat_id=? '
                                       'AND lower(username)=lower(?) LIMIT 1', (chat.id, arg))
                if rows:
                    other = tuple(rows[0])
            if other is None or other[0] == me.id:
                return await _reply(update, 'reply to someone with /compare, or use /compare @username')
            a, b, pa, pb = await asyncio.gather(compare_side(db, chat.id, me.id, me.full_name, me.username),
                                                compare_side(db, chat.id, other[0], other[1], other[2]),
                                                _user_photo(service, me.id), _user_photo(service, other[0]))
            await _send(update, context, await render(duel.compare, a, b, pa, pb), 'compare.jpg')
        except Exception as exc:
            LOG.warning('/compare failed | cause=%s', type(exc).__name__)
            await _reply(update, 'compare is not available right now')

    for name, fn in (('rewind', replay), ('hours', hours), ('compare', compare)):
        app.add_handler(CommandHandler(name, fn))
    from . import handlers
    for name, text in (('rewind', 'Motion rewind of the last 14 days'), ('hours', 'Your activity clock'),
                       ('compare', 'Head to head with another member')):
        if not any(row[0] == name for row in handlers.COMMON):
            handlers.COMMON.append((name, text))
    return True
