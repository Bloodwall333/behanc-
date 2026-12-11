"""Reuse only Wikiquote records already stored by philosophy_live_v62823.

Never invents a quotation, resets usage, or touches unrelated SQLite tables.
Import into a bot package with existing philosophy_live_v62823 module.
"""
from __future__ import annotations
from contextlib import closing
import logging
import sqlite3
import time

LOG = logging.getLogger('media_guard.philosophy_recovery_v62856')
MIN_REUSE_SECONDS = 30 * 60


def recycle_sourced_quote(data_dir, chat_id, recent=()):
    """After full library exhaustion, reissue the oldest eligible *sourced* text.

    Returns None for empty library or if all used citations are still too recent.
    Uses original module's lock, DB location/schema, and single atomic transaction.
    """
    from . import philosophy_live_v62823 as live
    blocked = set(recent or ())
    now = int(time.time())
    with live._DB_LOCK:
        with closing(live._open(data_dir)) as con:
            con.execute('BEGIN IMMEDIATE')
            try:
                # Only used quotations qualify here. The legacy _one() always
                # prioritizes entries that this group has never received.
                rows = con.execute('''
                    SELECT e.id, e.author, e.text, e.work, e.source_url,
                           e.revision, e.content_hash, e.attribution, u.used_at
                    FROM usage AS u
                    INNER JOIN entries AS e ON e.id=u.quote_id
                    WHERE u.chat_id=? AND u.used_at<=?
                    ORDER BY u.used_at ASC LIMIT 250
                ''', (int(chat_id), now-MIN_REUSE_SECONDS)).fetchall()
                if not rows:
                    con.commit()
                    return None
                last = con.execute('SELECT author FROM last_author WHERE chat_id=?',
                                   (int(chat_id),)).fetchone()
                previous = last['author'] if last else None
                # Prefer non-recent hashes, different authors, and older usage.
                choice = min(rows, key=lambda r: (
                    1 if r['content_hash'] in blocked else 0,
                    1 if r['author'] == previous else 0,
                    int(r['used_at'])))
                con.execute('UPDATE usage SET used_at=? WHERE chat_id=? AND quote_id=?',
                            (now, int(chat_id), int(choice['id'])))
                con.execute('INSERT INTO last_author(chat_id, author) VALUES(?,?) '
                            'ON CONFLICT(chat_id) DO UPDATE SET author=excluded.author',
                            (int(chat_id), choice['author']))
                con.commit()
                LOG.info('MG56 PHILOSOPHY | reused_verified_source=1 | group_rotation=1')
                return {'author':choice['author'], 'text':choice['text'],
                        'reference':choice['work'], 'url':choice['source_url'],
                        'kind':'referência na Wikiquote', 'key':choice['content_hash'],
                        'revision':int(choice['revision']), 'attribution':choice['attribution']}
            except BaseException:
                con.rollback()
                raise
