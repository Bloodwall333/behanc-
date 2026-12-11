"""Independent v6.27.9 monochrome glassmorphism level-up notices with adjacent XP cards and no caption."""
from __future__ import annotations
from ..profile_photos_v62842 import ranking_photos as ranking_photos424  # BE424_RUNTIME_XP
import asyncio
import io
import logging
from .profile_manager import get_profile
from .statistics_engine import get_user_statistics
from .levelup_glass_v62850 import generate_levelup_notice  # BEHANC_LEVELUP_IDENTITY_62850
from .levelup_cover_v6279 import load_levelup_cover

LOG=logging.getLogger('media_guard.xp.notify')

async def _xp_neighbors(db, chat_id, user_id):
    row = await db.user(chat_id, user_id)
    if row is None:
        return None, None
    xp = int(row['xp']); messages = int(row['messages']); uid = int(row['user_id'])
    async with db.db.execute('''SELECT * FROM xp_users WHERE chat_id=? AND
        (xp>? OR (xp=? AND messages>?) OR (xp=? AND messages=? AND user_id<?))
        ORDER BY xp ASC,messages ASC,user_id DESC LIMIT 1''',
        (chat_id,xp,xp,messages,xp,messages,uid)) as cur:
        above = await cur.fetchone()
    async with db.db.execute('''SELECT * FROM xp_users WHERE chat_id=? AND
        (xp<? OR (xp=? AND messages<?) OR (xp=? AND messages=? AND user_id>?))
        ORDER BY xp DESC,messages DESC,user_id ASC LIMIT 1''',
        (chat_id,xp,xp,messages,xp,messages,uid)) as cur:
        below = await cur.fetchone()
    return (dict(above) if above else None, dict(below) if below else None)

async def _enrich_neighbor(db, row):
    if not row:
        return None
    rank = await db.rank(row['chat_id'], row['user_id'])
    global_messages = await db.global_messages(row['user_id'])
    return get_user_statistics(row, rank, global_messages)

async def notify_level_up(controller,row):
    db=controller.db
    cid,uid,level=row['chat_id'],row['user_id'],row['level']
    profile=await get_profile(db,cid,uid)
    if profile is None:
        await db.finish_notification(cid,uid,level,error='profile_not_found')
        return
    if profile['level'] != level:
        await db.finish_notification(cid,uid,level,telegram_id=0)
        return
    settings=await db.settings(cid)
    if not settings['announce']:
        await db.finish_notification(cid,uid,level,telegram_id=0)
        return
    try:
        above_raw, below_raw = await _xp_neighbors(db,cid,uid)
        above, below = await asyncio.gather(_enrich_neighbor(db,above_raw),_enrich_neighbor(db,below_raw))
        rows = [{'user_id':uid}]+[{'user_id':x['user_id']} for x in (above,below) if x]
        portraits = await ranking_photos424(controller,rows,budget=2.5)
        center_avatar = portraits.get(uid)
        above_avatar = portraits.get(above['user_id']) if above else None
        below_avatar = portraits.get(below['user_id']) if below else None
        bg = await asyncio.to_thread(load_levelup_cover, controller.service.config.data_dir, cid)
        async with controller.render_sem:
            card=await asyncio.to_thread(
                generate_levelup_notice,
                profile,
                center_avatar,
                above,
                above_avatar,
                below,
                below_avatar,
                bg,
            )
        msg=await controller.service.bot.send_photo(
            chat_id=cid,
            photo=io.BytesIO(card),
            filename='xp_levelup.jpg',
            disable_notification=False,
            write_timeout=50,
            read_timeout=40,
            connect_timeout=20,
            pool_timeout=20,
        )
        await db.finish_notification(cid,uid,level,telegram_id=msg.message_id)
    except Exception as exc:
        LOG.warning('Level card not delivered: %s',type(exc).__name__)
        await db.finish_notification(cid,uid,level,error=type(exc).__name__)
