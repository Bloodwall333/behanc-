"""Photo entry points used by the cards; the work is in native_avatar_v62881."""
from __future__ import annotations
import asyncio

from .native_avatar_v62881 import CARD_WAIT, photo_bytes, user_photo_from_service


async def photo_for_bot(bot,eid,*,is_group=False):
    return await photo_bytes(bot, eid, is_group=is_group)


async def user_photo(service,uid):
    return await user_photo_from_service(service,uid)


async def ranking_photos(controller,rows,budget=CARD_WAIT+1):
    # One global render deadline, instead of two sequential 3.5s batches.
    tasks={int(r['user_id']):asyncio.create_task(controller.avatar(int(r['user_id']))) for r in rows}
    try:
        done,_=await asyncio.wait(tasks.values(),timeout=budget) if tasks else (set(),set())
        return {uid:(task.result() if task in done and not task.cancelled() and task.exception() is None else None)
                for uid,task in tasks.items()}
    finally:
        for task in tasks.values():
            if not task.done():task.cancel()
        await asyncio.gather(*tasks.values(),return_exceptions=True)
