"""Per-service, byte-bounded photo reads; no alternate accounts or scraping."""
from __future__ import annotations
import asyncio
from collections import OrderedDict
import io
from pathlib import Path
import time

MAX_BYTES=2_000_000
TOTAL_BYTES=16_000_000
_LOADERS={}

def valid(raw):
    if not raw or len(raw)>MAX_BYTES:return False
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as im:
            if im.format not in ('JPEG','PNG','WEBP') or im.width*im.height>12_000_000:return False
            im.verify()
        return True
    except Exception:return False

def local_override(base,uid):
    if int(uid)<=0:return None
    folder=Path(base)/'xp'/'avatar_overrides';path=folder/f'{int(uid)}.jpg'
    if any(p.is_symlink() for p in (path,folder,folder.parent)):return None
    try:
        if path.is_file() and 0<path.stat().st_size<=MAX_BYTES:
            raw=path.read_bytes()
            return raw if valid(raw) else None
    except OSError:pass
    return None

class PhotoLoader:
    def __init__(self,bot):
        self.bot=bot;self.cache=OrderedDict();self.pending={};self.gate=asyncio.Semaphore(4)
        self.hits=0;self.misses=0;self.closed=False

    def prune(self):
        now=time.monotonic()
        for key,row in tuple(self.cache.items()):
            if row[1]<now:self.cache.pop(key,None)
        used=sum(len(r[2] or b'') for r in self.cache.values())
        while self.cache and (len(self.cache)>128 or used>TOTAL_BYTES):
            _,row=self.cache.popitem(last=False);used-=len(row[2] or b'')

    async def _download(self,fid):
        obj=await self.bot.get_file(fid,read_timeout=4,connect_timeout=3,pool_timeout=3)
        size=getattr(obj,'file_size',None)
        if size is not None and not 0<size<=MAX_BYTES:return None
        raw=bytes(await obj.download_as_bytearray(read_timeout=5,connect_timeout=3,pool_timeout=3))
        return raw if await asyncio.to_thread(valid,raw) else None

    async def _fetch(self,key):
        group,eid=key
        ids=[];metadata_ok=False
        try:
            async with asyncio.timeout(18):
                async with self.gate:
                    if not group:
                        # Each endpoint gets its own budget: a failed history
                        # request must not skip getChat's visible public photo.
                        try:
                            async with asyncio.timeout(4.5):
                                photos=await self.bot.get_user_profile_photos(eid,limit=1,
                                    read_timeout=3.5,connect_timeout=2.5,pool_timeout=2.5)
                            metadata_ok=True
                            rows=getattr(photos,'photos',()) or ()
                            if rows:
                                sizes=sorted(rows[0],key=lambda p:getattr(p,'width',0)*getattr(p,'height',0),reverse=True)
                                ids.extend(p.file_id for p in sizes if getattr(p,'file_size',0) is None or getattr(p,'file_size',0)<=MAX_BYTES)
                        except asyncio.CancelledError:raise
                        except Exception:pass
                    # Try the history photograph first. If file_id/download
                    # fails, continue through independent sizes and getChat.
                    for fid in dict.fromkeys(ids[:3]):
                        try:
                            async with asyncio.timeout(6):raw=await self._download(fid)
                            if raw:return raw,True
                        except asyncio.CancelledError:raise
                        except Exception:pass
                    try:
                        async with asyncio.timeout(4.5):
                            chat=await self.bot.get_chat(eid,read_timeout=3.5,connect_timeout=2.5,pool_timeout=2.5)
                        metadata_ok=True
                        photo=getattr(chat,'photo',None)
                        for fid in dict.fromkeys(filter(None,[getattr(photo,'big_file_id',None),getattr(photo,'small_file_id',None)])):
                            if fid in ids:continue
                            try:
                                async with asyncio.timeout(6):raw=await self._download(fid)
                                if raw:return raw,True
                            except asyncio.CancelledError:raise
                            except Exception:pass
                    except asyncio.CancelledError:raise
                    except Exception:pass
        except asyncio.CancelledError:raise
        except Exception:pass
        return None,metadata_ok

    async def _load(self,key):
        raw,confirmed=await self._fetch(key)
        now=time.monotonic();old=self.cache.get(key)
        if raw is None and not confirmed and old and old[1]>now and old[2]:
            self.cache[key]=(now+3,old[1],old[2]);return old[2]
        ttl=110 if raw else (8 if confirmed else 2)
        self.cache[key]=(now+ttl,now+(1800 if raw else ttl),raw)
        self.cache.move_to_end(key);self.prune()
        return raw

    def _done(self,key,task):
        if self.pending.get(key) is task:self.pending.pop(key,None)
        if not task.cancelled():task.exception()

    async def get(self,eid,*,group=False):
        if self.closed:return None
        eid=int(eid)
        if (group and eid>=0) or (not group and eid<=0):return None
        key=(bool(group),eid);now=time.monotonic();row=self.cache.get(key)
        if row and row[0]>now:
            self.hits+=1;self.cache.move_to_end(key);return row[2]
        task=self.pending.get(key)
        if task is None:
            if len(self.pending)>=24:return row[2] if row and row[1]>now else None
            self.misses+=1;task=asyncio.create_task(self._load(key),name='be42-profile-read')
            self.pending[key]=task;task.add_done_callback(lambda t:self._done(key,t))
        if row and row[2] and row[1]>now:return row[2]
        # Canceling a render's wait must not discard an in-flight image.
        return await asyncio.shield(task)

    async def close(self):
        self.closed=True
        for task in list(self.pending.values()):task.cancel()
        await asyncio.gather(*list(self.pending.values()),return_exceptions=True)
        self.pending.clear();self.cache.clear()
        pair=_LOADERS.get(id(self.bot))
        if pair and pair[1] is self:_LOADERS.pop(id(self.bot),None)

def for_bot(bot):
    pair=_LOADERS.get(id(bot))
    if pair and pair[0] is bot:return pair[1]
    if len(_LOADERS)>=2:raise RuntimeError('Unexpected extra bot photo context')
    item=PhotoLoader(bot);_LOADERS[id(bot)]=(bot,item);return item

async def photo_for_bot(bot,eid,*,is_group=False):
    from .native_avatar_v62881 import photo_bytes
    return await photo_bytes(bot, eid, is_group=is_group)

def loader(service):
    found=getattr(service,'_integrity42_photos',None)
    if found is None:
        found=for_bot(service.bot);service._integrity42_photos=found
    return found

async def user_photo(service,uid):
    # One avatar path for every card: override, then the 24 h memory+disk cache.
    from .native_avatar_v62881 import user_photo_from_service
    return await user_photo_from_service(service,uid)

async def ranking_photos(controller,rows,budget=6):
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
