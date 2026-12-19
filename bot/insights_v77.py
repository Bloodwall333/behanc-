"""/stats, /streak, /recap and /status cards (bot/ui/insights.py), plus a Sunday recap.

Data comes from the XP database (service.xp.db): xp_events for hours and local days,
xp_daily for streaks. Read-only queries, rendered in a thread.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import platform
import time
from zoneinfo import ZoneInfo

from telegram.ext import CommandHandler

LOG = logging.getLogger(__name__)
try:
    TZ = ZoneInfo(os.environ.get('GC_TIMEZONE', 'America/Bahia'))
except (KeyError, ValueError):
    TZ = ZoneInfo('America/Bahia')
RECAP_MIN_MESSAGES = 30
_index_ready = False


def _db(service):
    xp = getattr(service, 'xp', None)
    db = getattr(getattr(xp, 'db', None), 'db', None)
    if db is None:
        raise RuntimeError('experience database not open')
    return db


async def _rows(db, sql, args=()):
    async with db.execute(sql, args) as cur:
        return await cur.fetchall()


async def _ensure_index(db):
    global _index_ready
    if not _index_ready:
        await db.execute('CREATE INDEX IF NOT EXISTS xp_events_by_time ON xp_events(chat_id,received_at)')
        await db.commit()
        _index_ready = True


async def _hourly(db, chat_id, since):
    """{utc hour start: accepted messages} for one chat since ``since``."""
    await _ensure_index(db)
    rows = await _rows(db, 'SELECT received_at/3600, COUNT(*) FROM xp_events WHERE chat_id=? AND received_at>=? '
                           'AND accepted=1 GROUP BY 1', (chat_id, int(since)))
    return {int(h) * 3600: int(n) for h, n in rows}


def _local(ts):
    return dt.datetime.fromtimestamp(ts, TZ)


async def _group_photo(bot, chat_id):
    try:
        from .native_avatar_v62881 import photo_bytes
        return await asyncio.wait_for(photo_bytes(bot, chat_id, is_group=True), 6)
    except Exception:
        return None


async def _user_photo(service, uid):
    try:
        return await asyncio.wait_for(service.xp.avatar(uid), 6)
    except Exception:
        return None


async def _send(update, context, data, name):
    from .xp.photo_delivery_v6132 import deliver_photo
    await deliver_photo(message=update.effective_message, bot=context.bot, chat_id=update.effective_chat.id,
                        data=data, filename=name, logger=LOG, label=name)


async def _reply(update, text):
    try:
        await update.effective_message.reply_text(text, allow_sending_without_reply=True)
    except Exception:
        pass


def _in_group(update):
    chat = update.effective_chat
    return chat is not None and chat.type in ('group', 'supergroup')


# ------------------------------------------------------------------- data


async def stats_data(db, chat_id, now=None):
    now = now or time.time()
    today = _local(now).date()
    start = dt.datetime.combine(today - dt.timedelta(days=29), dt.time(), TZ).timestamp()
    hours = await _hourly(db, chat_id, start)
    daily = [0] * 30
    heat = [[0] * 24 for _ in range(7)]
    for ts, n in hours.items():
        lt = _local(ts)
        idx = (lt.date() - (today - dt.timedelta(days=29))).days
        if 0 <= idx < 30:
            daily[idx] += n
        heat[lt.weekday()][lt.hour] += n
    week_start = now - 7 * 86400
    prev = await _rows(db, 'SELECT COUNT(*) FROM xp_events WHERE chat_id=? AND accepted=1 AND received_at>=? AND received_at<?',
                       (chat_id, int(now - 14 * 86400), int(now - 7 * 86400)))
    week = sum(n for ts, n in hours.items() if ts + 3600 > now - 7 * 86400)
    active = await _rows(db, 'SELECT COUNT(DISTINCT user_id) FROM xp_events WHERE chat_id=? AND accepted=1 AND received_at>=?',
                         (chat_id, int(week_start)))
    members = await _rows(db, 'SELECT COUNT(*) FROM xp_users WHERE chat_id=?', (chat_id,))
    first = today - dt.timedelta(days=29)
    return dict(week=week, prev_week=int(prev[0][0]), active_week=int(active[0][0]), members=int(members[0][0]),
                today=daily[-1], daily=daily, heat=heat, first_label=f'{first.day} {first:%b}'.lower(), last_label='today')


def streaks(days):
    """(current, best, active in the last 30 days) from a set of ISO days (UTC, like xp_daily)."""
    today = dt.datetime.now(dt.timezone.utc).date()
    have = {dt.date.fromisoformat(d) for d in days}
    cur = 0
    probe = today if today in have else today - dt.timedelta(days=1)
    while probe in have:
        cur += 1
        probe -= dt.timedelta(days=1)
    best = run = 0
    prev = None
    for d in sorted(have):
        run = run + 1 if prev and (d - prev).days == 1 else 1
        best = max(best, run)
        prev = d
    recent = sum(1 for d in have if (today - d).days < 30)
    return cur, max(best, cur), recent


async def streak_data(db, chat_id, uid):
    rows = await _rows(db, 'SELECT day,messages FROM xp_daily WHERE chat_id=? AND user_id=? AND messages>0', (chat_id, uid))
    counts = {r[0]: int(r[1]) for r in rows}
    cur, best, recent = streaks(counts)
    today = dt.datetime.now(dt.timezone.utc).date()
    cal = [counts.get((today - dt.timedelta(days=34 - i)).isoformat(), 0) for i in range(35)]
    return dict(current=cur, best=best, active_30=recent, today_count=cal[-1], alive=bool(cal[-1]),
                calendar=cal, today_date=today)


async def recap_data(db, chat_id, now=None):
    now = now or time.time()
    today = _local(now).date()
    first = today - dt.timedelta(days=6)
    start = dt.datetime.combine(first, dt.time(), TZ).timestamp()
    hours = await _hourly(db, chat_id, start - 7 * 86400)
    per = [0] * 7
    by_hour = [0] * 24
    prev = 0
    for ts, n in hours.items():
        if ts < start:
            prev += n
            continue
        lt = _local(ts)
        idx = (lt.date() - first).days
        if 0 <= idx < 7:
            per[idx] += n
            by_hour[lt.hour] += n
    top = await _rows(db, '''SELECT e.user_id, COUNT(*) AS n, u.name, u.username FROM xp_events e
        LEFT JOIN xp_users u ON u.chat_id=e.chat_id AND u.user_id=e.user_id
        WHERE e.chat_id=? AND e.accepted=1 AND e.received_at>=? GROUP BY e.user_id ORDER BY n DESC LIMIT 3''',
                      (chat_id, int(start)))
    active = await _rows(db, 'SELECT COUNT(DISTINCT user_id) FROM xp_events WHERE chat_id=? AND accepted=1 AND received_at>=?',
                         (chat_id, int(start)))
    peak = f'{max(range(24), key=lambda h: by_hour[h]):02d}:00' if any(by_hour) else '—'
    labels = [('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')[(first + dt.timedelta(days=i)).weekday()] for i in range(7)]
    return dict(week=sum(per), prev_week=prev, per_day=per, day_labels=labels, active=int(active[0][0]), peak_hour=peak,
                range_label=f'{first:%b} {first.day} – {today:%b} {today.day}'.lower(),
                top=[dict(user_id=r[0], messages=int(r[1]), name=r[2], username=r[3]) for r in top])


def _uptime(seconds):
    s = int(seconds or 0)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    return f'{d}d {h}h' if d else (f'{h}h {m}m' if h else f'{m}m')


def _rss_mb():
    try:
        with open('/proc/self/statm') as fh:
            return int(fh.read().split()[1]) * os.sysconf('SC_PAGE_SIZE') / 2**20
    except (OSError, ValueError, IndexError):
        return None


def status_data(service):
    ops = getattr(service, 'ops53', None)
    pulse = ops.pulse() if ops else {}
    # True percentiles of 100 ms loop-lag samples (bot/loop_metrics), not maxima of 30 s windows.
    from .loop_metrics import metrics
    loop = metrics.loop_percentiles()
    lags = [round(v * 1000, 1) for v in list(metrics.samples)][-90:]
    p50, p95 = loop['p50_ms'], loop['p95_ms']
    if p50 is None:
        p50, p95 = pulse.get('lag_p50_ms'), pulse.get('lag_p95_ms')
    voice = getattr(service, 'voice', None)
    v_on = bool(getattr(voice, 'connected', False))
    v_state = str(getattr(voice, 'state', '') or '').replace('_', ' ')
    music = getattr(service, 'music', None)
    current = getattr(music, 'current', None)
    queue = len(getattr(music, 'queue', ()) or ())
    rss = _rss_mb()
    peak = pulse.get('peak_rss_mib')
    ok = (p95 is None or p95 < 500) and int(pulse.get('failed_delivery_or_processing') or 0) < 5
    captured = int(pulse.get('captured') or 0)
    return dict(
        ok=ok, state_text='all systems normal' if ok else 'slow event loop',
        uptime=_uptime(pulse.get('uptime_seconds', 0)) if pulse else '—',
        version=f'behanc · python {platform.python_version()}',
        lag=lags, lag_p50=f'{p50:.0f} ms' if p50 is not None else '—', lag_p95=f'{p95:.0f} ms' if p95 is not None else '—',
        voice='connected' if v_on else 'offline', voice_sub=v_state or ('in call' if v_on else 'not in a call'),
        music='playing' if current else 'idle', music_sub=f'{queue} in queue',
        memory=f'{rss:.0f} MB' if rss else '—', memory_sub=f'peak {peak:.0f} MB' if peak else '',
        tasks=str(pulse.get('tasks', '—')), incidents=f'{captured} incident{"s" if captured != 1 else ""} recorded')


# --------------------------------------------------------------- handlers


def install(app, service):
    from .ui import insights as ui
    sem = asyncio.Semaphore(2)

    async def render(fn, *args):
        async with sem:
            return await asyncio.to_thread(fn, *args)

    async def stats(update, context):
        if not _in_group(update):
            return await _reply(update, 'use /stats inside a group')
        try:
            chat = update.effective_chat
            data, photo = await asyncio.gather(stats_data(_db(service), chat.id), _group_photo(context.bot, chat.id))
            await _send(update, context, await render(ui.group_stats, chat.title or 'group', data, photo), 'stats.jpg')
        except Exception as exc:
            LOG.warning('/stats failed | cause=%s', type(exc).__name__)
            await _reply(update, 'stats are not available right now')

    async def streak(update, context):
        if not _in_group(update):
            return await _reply(update, 'use /streak inside a group')
        try:
            msg = update.effective_message
            reply = getattr(msg, 'reply_to_message', None)
            user = reply.from_user if reply and reply.from_user and not reply.from_user.is_bot else update.effective_user
            data, photo = await asyncio.gather(streak_data(_db(service), update.effective_chat.id, user.id),
                                               _user_photo(service, user.id))
            await _send(update, context, await render(ui.streak, user.full_name, user.username, data, photo), 'streak.jpg')
        except Exception as exc:
            LOG.warning('/streak failed | cause=%s', type(exc).__name__)
            await _reply(update, 'streak is not available right now')

    async def post_recap(bot, chat_id, title, reply_to=None):
        db = _db(service)
        data = await recap_data(db, chat_id)
        photos = await asyncio.gather(_group_photo(bot, chat_id),
                                      *(_user_photo(service, e['user_id']) for e in data['top']))
        raw = await render(ui.weekly_recap, title or 'group', data, photos[0], photos[1:])
        from .xp.photo_delivery_v6132 import deliver_photo
        await deliver_photo(message=reply_to, bot=bot, chat_id=chat_id, data=raw, filename='recap.jpg', logger=LOG,
                            label='recap')

    async def is_admin(update):
        try:
            await service.xp.is_admin(update)
            return True
        except Exception:
            return False

    async def recap(update, context):
        if not _in_group(update):
            return await _reply(update, 'use /recap inside a group')
        chat = update.effective_chat
        arg = (context.args or [''])[0].casefold()
        if arg in ('on', 'off'):
            if not await is_admin(update):
                return await _reply(update, 'only group admins can change the weekly recap')
            db = _db(service)
            async with service.xp.db.lock:
                if arg == 'off':
                    await db.execute('INSERT OR REPLACE INTO xp_meta VALUES(?,?)', (f'recap_off:{chat.id}', '1'))
                else:
                    await db.execute('DELETE FROM xp_meta WHERE key=?', (f'recap_off:{chat.id}',))
                await db.commit()
            return await _reply(update, f'weekly recap {"on · every sunday at 21:00" if arg == "on" else "off"}')
        try:
            await post_recap(context.bot, chat.id, chat.title, update.effective_message)
        except Exception as exc:
            LOG.warning('/recap failed | cause=%s', type(exc).__name__)
            await _reply(update, 'recap is not available right now')

    async def status(update, context):
        if not await is_admin(update) and update.effective_chat and update.effective_chat.type != 'private':
            return await _reply(update, 'group administrators only')
        try:
            await _send(update, context, await render(ui.bot_status, status_data(service)), 'status.jpg')
        except Exception as exc:
            LOG.warning('/status failed | cause=%s', type(exc).__name__)
            await _reply(update, 'status is not available right now')

    async def sunday(context):
        try:
            db = _db(service)
            rows = await _rows(db, '''SELECT e.chat_id FROM xp_events e WHERE e.received_at>=? AND e.accepted=1
                GROUP BY e.chat_id HAVING COUNT(*)>=?''', (int(time.time() - 7 * 86400), RECAP_MIN_MESSAGES))
            off = {r[0] for r in await _rows(db, "SELECT key FROM xp_meta WHERE key LIKE 'recap_off:%'")}
        except Exception as exc:
            LOG.warning('weekly recap skipped | cause=%s', type(exc).__name__)
            return
        for (chat_id,) in rows:
            if f'recap_off:{chat_id}' in off:
                continue
            try:
                chat = await context.bot.get_chat(chat_id)
                await post_recap(context.bot, chat_id, chat.title)
            except Exception as exc:
                LOG.warning('weekly recap failed | group=%s | cause=%s', chat_id, type(exc).__name__)
            await asyncio.sleep(2)

    for name, fn in (('stats', stats), ('streak', streak), ('recap', recap), ('status', status)):
        app.add_handler(CommandHandler(name, fn))
    jq = getattr(app, 'job_queue', None)
    if jq is not None:
        jq.run_daily(sunday, time=dt.time(21, 0, tzinfo=TZ), days=(0,), name='behanc-weekly-recap',
                     job_kwargs={'misfire_grace_time': 3600, 'coalesce': True, 'max_instances': 1})
    else:
        LOG.info('weekly recap: no job queue, only /recap on demand')
    from . import handlers
    for name, text in (('stats', 'Group activity dashboard'), ('streak', 'Your daily message streak'),
                       ('recap', 'This week in the group')):
        if not any(row[0] == name for row in handlers.COMMON):
            handlers.COMMON.append((name, text))
    for name, text in (('status', 'Bot health card'), ('recap', 'Weekly recap on/off')):
        if not any(row[0] == name for row in handlers.ADMIN):
            handlers.ADMIN.append((name, text))
    return True
