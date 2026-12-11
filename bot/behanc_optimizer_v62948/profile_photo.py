"""Bounded, identity-safe backup avatar retrieval for the /w rank.

Only public Bot API profile photos, never impersonate a photo when private/unavailable.
"""
from __future__ import annotations
import asyncio
from collections import OrderedDict
import logging
import time

LOG=logging.getLogger('behanc.profile48')
_CACHE=OrderedDict()
_CACHE_MAX=16
_CACHE_LIMIT=350_000

async def fallback(bot, uid):
    uid=int(uid)
    if uid<=0:return None
    now=time.monotonic()
    if uid in _CACHE:
        expiry, blob=_CACHE[uid]
        if now<expiry:
            _CACHE.move_to_end(uid)
            return blob
        _CACHE.pop(uid,None)
    data=None
    try:
        pictures=await asyncio.wait_for(bot.get_user_profile_photos(uid,limit=1),timeout=2.5)
        records=getattr(pictures,'photos',None) or []
        if records:
            sizes=[p for p in records[0] if getattr(p,'file_id',None) and
                   (getattr(p,'file_size',0) or 0)<=_CACHE_LIMIT]
            if sizes:
                chosen=max(sizes,key=lambda p:getattr(p,'width',0)*getattr(p,'height',0))
                handle=await asyncio.wait_for(bot.get_file(chosen.file_id),timeout=2.5)
                raw=await asyncio.wait_for(handle.download_as_bytearray(),timeout=4.0)
                if len(raw)<=_CACHE_LIMIT:data=bytes(raw)
    except asyncio.CancelledError:raise
    except Exception as exc:
        LOG.debug('RANK48 photo unavailable uid=%s kind=%s',uid,type(exc).__name__)
    _CACHE[uid]=(time.monotonic()+(300 if data else 90),data)
    _CACHE.move_to_end(uid)
    while len(_CACHE)>_CACHE_MAX:_CACHE.popitem(last=False)
    return data
