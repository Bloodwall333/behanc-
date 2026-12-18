import asyncio
import time

from bot.xp.database_manager import XPDatabase


def test_prune_events_deletes_only_old_rows_in_batches(tmp_path):
    async def run():
        db = XPDatabase(tmp_path / 'xp.sqlite3')
        await db.open()
        now = int(time.time())
        rows = [(1, 1, i, now - 100*86400, 1) for i in range(25)] + [(1, 1, 100+i, now - 5*86400, 1) for i in range(3)]
        await db.db.executemany('INSERT INTO xp_events VALUES (?,?,?,?,?)', rows)
        await db.db.commit()
        removed = await db.prune_events(90, batch=10)
        async with db.db.execute('SELECT COUNT(*) FROM xp_events') as cur:
            left = (await cur.fetchone())[0]
        await db.close()
        return removed, left
    assert asyncio.run(run()) == (25, 3)
