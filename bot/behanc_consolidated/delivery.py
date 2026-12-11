"""One acknowledged media delivery, without automatic retries on uncertainty."""
from __future__ import annotations
import asyncio
import io
import sqlite3
import time


class Reservations:
    def __init__(self, path):
        self.path = path

    def action(self, operation, chat, key, *, state=None, message=None):
        with sqlite3.connect(self.path, timeout=.25) as db:
            db.execute('CREATE TABLE IF NOT EXISTS behanc_meme_delivery ('
                       'chat INTEGER NOT NULL, key TEXT NOT NULL, state TEXT NOT NULL, '
                       'at REAL NOT NULL, message INTEGER, PRIMARY KEY(chat,key))')
            if operation == 'reserve':
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT state,at FROM behanc_meme_delivery WHERE chat=? AND key=?', (chat, key)).fetchone()
                if row and (row[0] in ('sent', 'sending', 'uncertain') or time.time() - row[1] < 180):
                    return False
                db.execute('INSERT OR REPLACE INTO behanc_meme_delivery VALUES(?,?,?,?,NULL)',
                           (chat, key, 'reserved', time.time()))
                return True
            db.execute('UPDATE behanc_meme_delivery SET state=?,at=?,message=? WHERE chat=? AND key=?',
                       (state, time.time(), message, chat, key))
            return True


async def send_media(bot, chat, data, *, thread=None, caption=None):
    kind = data.get('kind')
    raw = data.get('raw')
    if kind not in ('video', 'photo', 'animation') or not isinstance(raw, bytes) or not raw:
        raise ValueError('Validated media required')
    reservation = data.get('_behanc_reservation')
    store = Reservations(reservation['db']) if reservation else None
    if store:
        await asyncio.to_thread(store.action, 'state', chat, reservation['key'], state='sending')
    buffer = io.BytesIO(raw)
    buffer.name = data['filename']
    common = {'chat_id': chat, 'message_thread_id': thread, 'caption': caption}
    try:
        if kind == 'photo':
            result = await bot.send_photo(photo=buffer, **common)
        elif kind == 'animation':
            result = await bot.send_animation(animation=buffer, **common)
        else:
            result = await bot.send_video(video=buffer, supports_streaming=True, **common)
    except BaseException as error:
        if store:
            safe_failure = type(error).__name__ in ('RetryAfter', 'Forbidden', 'BadRequest')
            await asyncio.shield(asyncio.to_thread(store.action, 'state', chat,
                reservation['key'], state='failed' if safe_failure else 'uncertain'))
        raise
    finally:
        buffer.close()
    if store:
        await asyncio.to_thread(store.action, 'state', chat, reservation['key'],
                                state='sent', message=result.message_id)
    return result
