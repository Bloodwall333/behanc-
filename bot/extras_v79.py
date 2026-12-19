"""/achievements, /topmusic, /onthisday, plus a one-line note when a badge unlocks.

Data: XP database (xp_users, xp_daily, xp_events) and music_plays, a small table
filled by Music.enqueue (note_play). Read-mostly; cards render in a thread.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time

from telegram.ext import CommandHandler, MessageHandler, filters

from .insights_v77 import TZ, _db, _group_photo, _in_group, _rows, _send, _user_photo, streaks
from .ui import text as T

LOG = logging.getLogger(__name__)
_SERVICE = None
_ready = False
_checked: dict[tuple, float] = {}
CHECK_EVERY = 600

BADGES = (  # key, title, detail
    ('streak7', '7-day streak', '7 days in a row'),
    ('streak30', '30-day streak', '30 days in a row'),
    ('night', 'Night owl', '100 msgs after midnight'),
    ('early', 'Early bird', '100 msgs before 8am'),
    ('k1', '1k club', '1,000 msgs'),
    ('k10', '10k club', '10,000 msgs'),
    ('dj', 'DJ', '50 tracks queued'),
)


async def _schema(db):
    global _ready
    if not _ready:
        await db.execute('CREATE TABLE IF NOT EXISTS music_plays(chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, '
                         'title TEXT NOT NULL, artist TEXT, at INTEGER NOT NULL)')
        await db.execute('CREATE INDEX IF NOT EXISTS music_plays_by_chat ON music_plays(chat_id, at)')
        await db.commit()
        _ready = True


def note_play(service, chat_id, track) -> None:
    """Called by Music.enqueue after a track joins the queue. Never raises."""
    try:
        asyncio.get_running_loop().create_task(_record(service, int(chat_id), track))
    except Exception:
        pass


async def _record(service, chat_id, track):
    try:
        db = _db(service)
        await _schema(db)
        uid = int(getattr(track, 'requester', 0) or 0)
        async with service.xp.db.lock:
            await db.execute('INSERT INTO music_plays VALUES(?,?,?,?,?)',
                             (chat_id, uid, str(getattr(track, 'title', '') or '')[:200],
                              str(getattr(track, 'artist', '') or '')[:120], int(time.time())))
            await db.commit()
        if uid:
            await _check(service, None, chat_id, uid)
    except Exception as exc:
        LOG.debug('music play not recorded: %s', type(exc).__name__)


async def badge_data(db, chat_id, uid):
    await _schema(db)
    days = await _rows(db, 'SELECT day FROM xp_daily WHERE chat_id=? AND user_id=? AND messages>0', (chat_id, uid))
    cur, best, _ = streaks({r[0] for r in days})
    row = await _rows(db, 'SELECT messages FROM xp_users WHERE chat_id=? AND user_id=?', (chat_id, uid))
    msgs = int(row[0][0]) if row else 0
    hours = await _rows(db, 'SELECT received_at FROM xp_events WHERE chat_id=? AND user_id=? AND accepted=1 '
                            'ORDER BY received_at DESC LIMIT 5000', (chat_id, uid))
    night = early = 0
    for (ts,) in hours:
        h = dt.datetime.fromtimestamp(ts, TZ).hour
        night += h < 5
        early += 5 <= h < 8
    dj = (await _rows(db, 'SELECT COUNT(*) FROM music_plays WHERE chat_id=? AND user_id=?', (chat_id, uid)))[0][0]
    have = {'streak7': (best, 7), 'streak30': (best, 30), 'night': (night, 100), 'early': (early, 100),
            'k1': (msgs, 1000), 'k10': (msgs, 10000), 'dj': (int(dj), 50)}
    return [dict(key=k, title=t, detail=d, got=have[k][0] >= have[k][1], progress=min(1.0, have[k][0] / have[k][1]))
            for k, t, d in BADGES]


async def _check(service, bot, chat_id, uid, name=None):
    """Post one line per newly unlocked badge. First check for a user only stores a baseline."""
    db = _db(service)
    badges = await badge_data(db, chat_id, uid)
    now = {b['key'] for b in badges if b['got']}
    key = f'badges:{chat_id}:{uid}'
    row = await _rows(db, 'SELECT value FROM xp_meta WHERE key=?', (key,))
    before = set(row[0][0].split(',')) - {''} if row else None
    if before is not None and now <= before:
        return
    async with service.xp.db.lock:
        await db.execute('INSERT OR REPLACE INTO xp_meta VALUES(?,?)', (key, ','.join(sorted(now | (before or set())))))
        await db.commit()
    if before is None:
        return
    bot = bot or getattr(getattr(service, 'app', None), 'bot', None) or getattr(service, 'bot', None)
    if bot is None:
        return
    if name is None:
        r = await _rows(db, 'SELECT name FROM xp_users WHERE chat_id=? AND user_id=?', (chat_id, uid))
        name = r[0][0] if r else 'Someone'
    for b in badges:
        if b['key'] in now - before:
            try:
                await bot.send_message(chat_id, T.Raw(f'{T.b(name)} unlocked {T.b(b["title"])}. See all with /achievements.'),
                                       parse_mode='HTML', disable_notification=True)
            except Exception as exc:
                LOG.debug('badge note failed: %s', type(exc).__name__)


async def topmusic_data(db, chat_id, now=None):
    await _schema(db)
    since = int((now or time.time()) - 7 * 86400)
    tracks = await _rows(db, 'SELECT title, MAX(artist), COUNT(*) n FROM music_plays WHERE chat_id=? AND at>=? '
                             'GROUP BY lower(title) ORDER BY n DESC, MAX(at) DESC LIMIT 5', (chat_id, since))
    people = await _rows(db, 'SELECT p.user_id, u.name, u.username, COUNT(*) n FROM music_plays p LEFT JOIN xp_users u '
                             'ON u.chat_id=p.chat_id AND u.user_id=p.user_id WHERE p.chat_id=? AND p.at>=? AND p.user_id>0 '
                             'GROUP BY p.user_id ORDER BY n DESC LIMIT 3', (chat_id, since))
    agg = await _rows(db, 'SELECT COUNT(*), COUNT(DISTINCT lower(title)), COUNT(DISTINCT user_id) FROM music_plays '
                          'WHERE chat_id=? AND at>=?', (chat_id, since))
    return dict(total=agg[0][0], unique=agg[0][1], requesters=agg[0][2], range_label='last 7 days',
                tracks=[dict(title=t, artist=a, count=n) for t, a, n in tracks],
                people=[dict(user_id=u, name=nm, username=un, count=n) for u, nm, un, n in people])


async def onthisday_text(db, chat_id, uid, who, now=None):
    now = now or time.time()
    row = await _rows(db, 'SELECT first_at, messages FROM xp_users WHERE chat_id=? AND user_id=?', (chat_id, uid))
    if not row or not row[0][0]:
        return T.blocks(f'I have no messages from {who} in this group yet.', 'Talk a little and try again tomorrow.')
    first, msgs = int(row[0][0]), int(row[0][1])
    first_d = dt.datetime.fromtimestamp(first, TZ)
    days = max(0, (dt.datetime.fromtimestamp(now, TZ).date() - first_d.date()).days)
    today = dt.datetime.now(dt.timezone.utc).date()
    try:
        ago = today.replace(year=today.year - 1)
    except ValueError:
        ago = today - dt.timedelta(days=365)
    mine = await _rows(db, 'SELECT messages FROM xp_daily WHERE chat_id=? AND user_id=? AND day=?', (chat_id, uid, ago.isoformat()))
    group = await _rows(db, 'SELECT SUM(messages), COUNT(*) FROM xp_daily WHERE chat_id=? AND day=?', (chat_id, ago.isoformat()))
    you = 'You' if who == 'you' else who
    head = T.lines(f'{you} first talked here on {first_d.day} {first_d:%b %Y}, {T.count(days, "day")} ago.',
                   f'{"You have" if who == "you" else who + " has"} sent {T.num(msgs)} msgs since.')
    g_msgs, g_people = (int(group[0][0] or 0), int(group[0][1] or 0)) if group else (0, 0)
    if not g_msgs:
        year = 'Nobody talked here one year ago today.'
    else:
        year = T.bullets(f'One year ago today ({ago.day} {ago:%b %Y})', [
            f'{"you" if who == "you" else who} sent {T.num(int(mine[0][0]) if mine else 0)} msgs',
            f'the group sent {T.num(g_msgs)} msgs from {T.count(g_people, "person", "people")}'])
    return T.blocks(head, year, 'See your badges with /achievements.')


def _target(update):
    msg = update.effective_message
    reply = getattr(msg, 'reply_to_message', None)
    if reply and reply.from_user and not reply.from_user.is_bot:
        return reply.from_user, False
    return update.effective_user, True


async def _say(update, text):
    try:
        await update.effective_message.reply_text(text, parse_mode='HTML', allow_sending_without_reply=True)
    except Exception:
        pass


def install(app, service):
    global _SERVICE
    _SERVICE = service
    from .ui import extras as ui
    sem = asyncio.Semaphore(2)

    async def render(fn, *args):
        async with sem:
            return await asyncio.to_thread(fn, *args)

    async def achievements(update, context):
        if not _in_group(update):
            return await _say(update, T.error('Use /achievements inside a group'))
        try:
            user, _ = _target(update)
            chat = update.effective_chat
            badges, photo = await asyncio.gather(badge_data(_db(service), chat.id, user.id), _user_photo(service, user.id))
            await _send(update, context, await render(ui.achievements, user.full_name, user.username,
                                                      tuple(badges), photo), 'achievements.jpg')
        except Exception as exc:
            LOG.warning('/achievements failed | cause=%s', type(exc).__name__)
            await _say(update, T.error('Achievements are not available right now', 'Try again in a minute'))

    async def topmusic(update, context):
        if not _in_group(update):
            return await _say(update, T.error('Use /topmusic inside a group'))
        try:
            chat = update.effective_chat
            data = await topmusic_data(_db(service), chat.id)
            photos = await asyncio.gather(_group_photo(context.bot, chat.id),
                                          *(_user_photo(service, p['user_id']) for p in data['people']))
            await _send(update, context, await render(ui.top_music, chat.title or 'group', data, photos[0], photos[1:]),
                        'topmusic.jpg')
        except Exception as exc:
            LOG.warning('/topmusic failed | cause=%s', type(exc).__name__)
            await _say(update, T.error('Top music is not available right now', 'Try again in a minute'))

    async def onthisday(update, context):
        if not _in_group(update):
            return await _say(update, T.error('Use /onthisday inside a group'))
        try:
            user, me = _target(update)
            await _say(update, await onthisday_text(_db(service), update.effective_chat.id, user.id,
                                                    'you' if me else (user.first_name or 'They')))
        except Exception as exc:
            LOG.warning('/onthisday failed | cause=%s', type(exc).__name__)
            await _say(update, T.error('That is not available right now', 'Try again in a minute'))

    async def watch(update, context):
        """Badge unlock check, at most once per member per 10 minutes."""
        user, chat = update.effective_user, update.effective_chat
        if not user or user.is_bot or not _in_group(update):
            return
        k = (chat.id, user.id)
        t = time.monotonic()
        if t - _checked.get(k, -CHECK_EVERY) < CHECK_EVERY:
            return
        _checked[k] = t
        if len(_checked) > 20000:
            _checked.clear()
        try:
            await _check(service, context.bot, chat.id, user.id, user.first_name)
        except Exception as exc:
            LOG.debug('badge check skipped: %s', type(exc).__name__)

    for name, fn in (('achievements', achievements), ('topmusic', topmusic), ('onthisday', onthisday)):
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.COMMAND, watch, block=False), group=97)
    return True
