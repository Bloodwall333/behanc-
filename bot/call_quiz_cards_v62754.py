from __future__ import annotations

import asyncio
import io
import logging
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, CommandHandler

LOG = logging.getLogger('media_guard.call_quiz_cards_v62754')
W, H = 1600, 900
MAX_AVATAR = 2_000_000
POLL_SECONDS = 60
GRACE_SECONDS = 150
BG_ASSET_NAME = 'inluvianna812_cwqw_bg.jpg'


def _font_candidates(bold: bool = False, serif: bool = False):
    if serif and bold:
        return (
            '/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf',
            '/usr/share/fonts/truetype/liberation2/LiberationSerif-Bold.ttf',
        )
    if serif:
        return (
            '/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf',
            '/usr/share/fonts/truetype/liberation2/LiberationSerif-Regular.ttf',
        )
    if bold:
        return (
            '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
            '/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf',
        )
    return (
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf',
    )


@lru_cache(maxsize=128)
def _font(size: int, bold: bool = False, serif: bool = False):
    for path in _font_candidates(bold, serif):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _clean(value, limit=140):
    text = ''.join(ch for ch in str(value or '') if ch.isprintable() and ch not in '\r\n\t')
    return text[:limit].strip()


def _fit(draw: ImageDraw.ImageDraw, text: str, max_width: int, high: int, low: int = 18, *, bold: bool = True, serif: bool = False):
    text = _clean(text) or 'Unknown'
    for size in range(high, low - 1, -1):
        font = _font(size, bold=bold, serif=serif)
        if draw.textbbox((0, 0), text, font=font)[2] <= max_width:
            return text, font
    font = _font(low, bold=bold, serif=serif)
    while text and draw.textbbox((0, 0), text + '…', font=font)[2] > max_width:
        text = text[:-1]
    return (text + '…') if text else 'Unknown', font


@lru_cache(maxsize=8)
def _asset_path():
    return (Path(__file__).resolve().parent.parent / 'assets' / BG_ASSET_NAME)


@lru_cache(maxsize=4)
def _background_base() -> Image.Image:
    asset = _asset_path()
    if asset.is_file():
        with Image.open(asset) as img:
            bg = ImageOps.exif_transpose(img).convert('RGB')
    else:
        bg = Image.new('RGB', (1536, 1536), '#050505')
        d = ImageDraw.Draw(bg)
        d.text((768, 768), 'inluvianna812', font=_font(56, bold=True, serif=True), fill=(180, 180, 180), anchor='mm')

    bg = ImageOps.fit(bg, (W, H), method=Image.Resampling.LANCZOS, centering=(0.54, 0.38))
    bg = ImageEnhance.Color(bg).enhance(0.0)
    bg = ImageEnhance.Contrast(bg).enhance(1.12)
    bg = ImageEnhance.Brightness(bg).enhance(0.56)
    rgba = bg.convert('RGBA')

    shade = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shade, 'RGBA')
    sd.rectangle((0, 0, W, H), fill=(0, 0, 0, 72))
    sd.ellipse((-260, 150, 980, 1180), fill=(255, 255, 255, 10))
    sd.ellipse((915, 90, 1640, 820), fill=(255, 255, 255, 7))
    rgba.alpha_composite(shade.filter(ImageFilter.GaussianBlur(30)))

    vignette = Image.new('L', (W, H), 0)
    vd = ImageDraw.Draw(vignette)
    vd.ellipse((-120, -80, W + 120, H + 80), fill=185)
    vignette = ImageOps.invert(vignette.filter(ImageFilter.GaussianBlur(90)))
    dark = Image.new('RGBA', (W, H), (0, 0, 0, 130))
    rgba = Image.composite(rgba, Image.alpha_composite(rgba, dark), ImageOps.invert(vignette))
    return rgba


@lru_cache(maxsize=16)
def _panel_mask(size: tuple[int, int], radius: int):
    w, h = size
    mask = Image.new('L', (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)
    return mask


def _glass(base: Image.Image, box, *, radius=42, fill=(10, 10, 10, 122), outline=(255, 255, 255, 96), shadow=46, blur=24):
    x0, y0, x1, y1 = map(int, box)
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    under = base.crop((x0, y0, x1, y1)).filter(ImageFilter.GaussianBlur(blur))
    mask = _panel_mask((w, h), radius)
    panel = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    panel.paste(under, (0, 0), mask)
    overlay = Image.new('RGBA', (w, h), fill)
    panel = Image.alpha_composite(panel, Image.composite(overlay, Image.new('RGBA', (w, h), (0, 0, 0, 0)), mask))
    draw = ImageDraw.Draw(panel, 'RGBA')
    draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, outline=outline, width=2)
    draw.line((radius + 18, 4, w - radius - 18, 4), fill=(255, 255, 255, 40), width=2)
    hi = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    hd = ImageDraw.Draw(hi, 'RGBA')
    hd.ellipse((-80, -140, w * 0.85, h * 0.48), fill=(255, 255, 255, 18))
    panel.alpha_composite(hi.filter(ImageFilter.GaussianBlur(28)))

    shadow_layer = Image.new('RGBA', base.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow_layer, 'RGBA').rounded_rectangle((x0, y0, x1, y1), radius=radius, fill=(255, 255, 255, shadow))
    base.alpha_composite(shadow_layer.filter(ImageFilter.GaussianBlur(22)))
    base.alpha_composite(panel, (x0, y0))


def _paste_avatar(base: Image.Image, raw: bytes | None, center, radius: int, label: str):
    x, y = center
    glow = Image.new('RGBA', base.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow, 'RGBA')
    gd.ellipse((x - radius - 34, y - radius - 34, x + radius + 34, y + radius + 34), fill=(255, 255, 255, 92))
    gd.ellipse((x - radius - 14, y - radius - 14, x + radius + 14, y + radius + 14), fill=(255, 255, 255, 58))
    base.alpha_composite(glow.filter(ImageFilter.GaussianBlur(34)))

    mask = Image.new('L', (radius * 2, radius * 2), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, radius * 2 - 1, radius * 2 - 1), fill=255)
    avatar_ok = False
    if raw and len(raw) <= 3_000_000:
        try:
            with Image.open(io.BytesIO(raw)) as img:
                avatar = ImageOps.fit(ImageOps.exif_transpose(img).convert('RGBA'), (radius * 2, radius * 2), method=Image.Resampling.LANCZOS)
            base.paste(avatar, (x - radius, y - radius), mask)
            avatar_ok = True
        except Exception:
            avatar_ok = False
    if not avatar_ok:
        pd = ImageDraw.Draw(base, 'RGBA')
        pd.ellipse((x - radius, y - radius, x + radius, y + radius), fill=(236, 236, 236, 255))
        initials = ''.join(part[:1] for part in _clean(label, 60).split()[:2]).upper() or '•'
        pd.text((x, y), initials, font=_font(max(30, int(radius * 0.6)), bold=True, serif=True), fill=(22, 22, 22, 255), anchor='mm')
    bd = ImageDraw.Draw(base, 'RGBA')
    bd.ellipse((x - radius - 6, y - radius - 6, x + radius + 6, y + radius + 6), outline=(255, 255, 255, 255), width=6)


def _weekday_name(value: str):
    table = {
        '0': 'Monday', '1': 'Tuesday', '2': 'Wednesday', '3': 'Thursday',
        '4': 'Friday', '5': 'Saturday', '6': 'Sunday'
    }
    return table.get(str(value), str(value))


def render_card(mode: str, payload: dict, avatar: bytes | None):
    # MG77: presentation only, preserve StatsStore and all real queries.
    from .glass_visual_v62777.ranking import render_card as glass_render_card
    return glass_render_card(mode, payload, avatar)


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

    def observe_participants(self, chat_id: int, participants: Iterable[dict], now: float | None = None):
        now = float(now or time.time())
        pmap = {}
        for item in participants or ():
            uid = item.get('user_id')
            if not uid:
                continue
            pmap[int(uid)] = item
        present = set(pmap)
        from datetime import datetime
        from zoneinfo import ZoneInfo
        weekday = datetime.fromtimestamp(now, ZoneInfo('America/Bahia')).weekday()
        with closing(self._db()) as db:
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
            pop = db.execute('SELECT COUNT(*) FROM call_totals WHERE chat_id=?', (int(chat_id),)).fetchone()[0]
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
        try:
            row = db.execute('SELECT correct,incorrect FROM scores WHERE chat_id=? AND user_id=?',
                             (int(chat_id), int(user_id))).fetchone() or (0, 0)
            correct, incorrect = map(int, row)
            pop = db.execute('SELECT COUNT(*) FROM scores WHERE chat_id=? AND (correct+incorrect)>0', (int(chat_id),)).fetchone()[0]
            if pop and (correct+incorrect)>0:
                rank = db.execute('''SELECT 1 + COUNT(*) FROM scores
                                     WHERE chat_id=? AND (correct+incorrect)>0 AND (correct>? OR (correct=? AND incorrect<?))''',
                                  (int(chat_id), correct, correct, incorrect)).fetchone()[0]
            else:
                rank = None
        except sqlite3.OperationalError:
            return {'correct': 0, 'incorrect': 0, 'rank': None, 'population': 0}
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
        self.photo_cache: dict[int, tuple[float, bytes | None]] = {}
        self.render_slots = asyncio.Semaphore(1)
        self._task = None
        self._last_sample = None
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
                            await asyncio.to_thread(self.store.observe_participants, voice.cfg.chat_id, entries, marker[2])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.debug('Call monitor skipped (%s)', type(exc).__name__)
            await asyncio.sleep(8)

    async def _photo(self, user_id: int):
        now = time.monotonic()
        cached = self.photo_cache.get(int(user_id))
        if cached and cached[0] > now:
            return cached[1]
        raw = None
        try:
            photos = await asyncio.wait_for(self.s.bot.get_user_profile_photos(int(user_id), limit=1), timeout=4)
            if photos.photos:
                file = await asyncio.wait_for(self.s.bot.get_file(photos.photos[0][-1].file_id), timeout=5)
                if file.file_size is None or file.file_size <= MAX_AVATAR:
                    data = await asyncio.wait_for(file.download_as_bytearray(), timeout=8)
                    if len(data) <= MAX_AVATAR:
                        raw = bytes(data)
        except (TelegramError, asyncio.TimeoutError, OSError):
            raw = None
        if len(self.photo_cache) > 120:
            self.photo_cache = {k: v for k, v in self.photo_cache.items() if v[0] > now}
        self.photo_cache[int(user_id)] = (now + (300 if raw else 60), raw)
        return raw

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
                raise ValueError('Usuário não identificado no histórico local do grupo. Use reply.')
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

    async def command_qw(self, update, context):
        chat = update.effective_chat
        if chat is None or chat.type not in ('group', 'supergroup'):
            return
        try:
            target = await self._resolve_target(update, context)
        except ValueError as exc:
            await self.s.bot.send_message(chat_id=chat.id, text=str(exc))
            raise ApplicationHandlerStop()
        await asyncio.to_thread(self.store.touch_profile, chat.id, target.user_id, target.name, target.username)
        score = await asyncio.to_thread(read_quiz_score, self.quiz_db_path, chat.id, target.user_id)
        avatar = await self._photo(target.user_id)
        answered = int(score['correct']) + int(score['incorrect'])
        accuracy = (100.0 * int(score['correct']) / answered) if answered else 0.0
        payload = {
            'display_name': target.name,
            'username': target.username,
            'correct': int(score['correct']),
            'incorrect': int(score['incorrect']),
            'answered': answered,
            'accuracy_text': f'{accuracy:.1f}%' if answered else 'No sample',
            'rank': int(score['rank']) if score['rank'] else None,
            'population': int(score['population'] or 0),
        }
        async with self.render_slots:
            raw = await asyncio.to_thread(render_card, 'quiz', payload, avatar)
        await self._send_card(update, raw, 'quiz_ranking.jpg')
        raise ApplicationHandlerStop()

    async def command_cw(self, update, context):
        chat = update.effective_chat
        if chat is None or chat.type not in ('group', 'supergroup'):
            return
        try:
            target = await self._resolve_target(update, context)
        except ValueError as exc:
            await self.s.bot.send_message(chat_id=chat.id, text=str(exc))
            raise ApplicationHandlerStop()
        await asyncio.to_thread(self.store.touch_profile, chat.id, target.user_id, target.name, target.username)
        stats = await asyncio.to_thread(self.store.call_stats, chat.id, target.user_id)
        avatar = await self._photo(target.user_id)
        total_seconds = int(stats.get('total_seconds') or 0)
        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        days = stats.get('days') or []
        if days:
            days_text = ' · '.join(f'{_weekday_name(day)} {sec // 60}m {sec % 60:02d}s' for day, sec in days[:2])
        else:
            days_text = 'No voice participation recorded yet'
        last_seen = float(stats.get('last_seen') or 0)
        if last_seen > 0:
            delta = max(0, int(time.time() - last_seen))
            if delta < 120:
                seen_text = 'Live recently'
            elif delta < 3600:
                seen_text = f'{delta // 60} minutes ago'
            else:
                seen_text = f'{delta // 3600} hours ago'
        else:
            seen_text = 'No live sample yet'
        payload = {
            'display_name': target.name,
            'username': target.username or stats.get('username') or '',
            'rank': stats.get('rank'),
            'population': stats.get('population', 0),
            'hours_text': f'{hours}h {minutes:02d}m',
            'days_text': days_text,
            'last_seen_text': seen_text,
        }
        async with self.render_slots:
            raw = await asyncio.to_thread(render_card, 'call', payload, avatar)
        await self._send_card(update, raw, 'call_ranking.jpg')
        raise ApplicationHandlerStop()


def install(app, service):
    module = CallQuizCards(service)
    app.add_handler(CommandHandler('qw', module.command_qw), group=-1)
    app.add_handler(CommandHandler('cw', module.command_cw), group=-1)
    service.call_quiz_cards_v62754 = module
    return module
