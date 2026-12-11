"""Pin the actual Telegraph announcement; never rewrite it as a status panel."""
from __future__ import annotations
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time


class TrackPins:
    def __init__(self, runtime, music, spawn):
        self.r,self.m,self.spawn=runtime,music,spawn
        self.lock=asyncio.Lock()
        self.legacy=None
        self.patches=[]
        self.mode=None
        self.started=False
        self.closed=False
        self.active=None
        self.pending=set()
        self.tick_job=None
        self.watch_job=None
        self.last_retry=0.0
        self.last_warning=-1000.0
        self.path=Path(runtime.s.config.data_dir)/'behanc65'/'music_pin.json'

    def live(self, track=None):
        return not self.closed and not getattr(self.m,'_request_skip',False) and self.r.allowed(self.m.chat_id) and (
            self.m.current is not None if track is None else self.m.current is track)

    def screen_notice(self):
        if not self.legacy:
            return None
        module=sys.modules.get(type(self.legacy).__module__)
        func=getattr(module,'screen_notice',None)
        return func(getattr(self.r.s,'screen',None)) if callable(func) else None

    def _patch(self, obj, name, new):
        old=getattr(obj,name)
        setattr(obj,name,new)
        self.patches.append((obj,name,old,new))
        return old

    async def start(self):
        if self.started or self.closed:
            return
        self.started=True
        candidate=getattr(self.r.s,'mg99_pin',None)
        required=('_lock','_pending_unpins','_id','_chat','_kind','_disabled_until',
                  '_save','_pin','_forget','_retry_pending','check_once')
        if candidate is not None:
            if (type(candidate).__name__!='SessionPins' or
                    not type(candidate).__module__.endswith('mg99_session_pin') or
                    not all(hasattr(candidate,k) for k in required)):
                self.mode='unsupported'
                self.r.index.capture('music.pin_integration','unknown existing pin coordinator; preserved',self.m.chat_id)
                return
            self.mode='legacy'
            self.legacy=candidate
            old_check=candidate.check_once
            async def check_once():
                # Screen keeps its existing coordinator. Active music waits
                # for a real Telegraph message instead of creating/editing text.
                if self.screen_notice() is not None:
                    return await old_check()
                if self.m.current is not None or self.m.queue:
                    return
                return await old_check()
            self._patch(candidate,'check_once',check_once)
            old_retry=candidate._retry_pending
            async def retry():
                # A prepared pin must not be unpinned while its RPC is pending.
                async with candidate._lock:
                    return await old_retry()
            self._patch(candidate,'_retry_pending',retry)
        else:
            self.mode='own'
            await asyncio.to_thread(self.load)
        self.watch_job=asyncio.create_task(self.watch(),name='behanc65_music_pins')
        self.schedule_tick()

    async def watch(self):
        while not self.closed:
            await asyncio.sleep(2)
            self.schedule_tick()

    def valid_pair(self, value):
        return isinstance(value,(tuple,list)) and len(value)==2 and all(
            type(v) is int for v in value) and value[0]==self.m.chat_id and value[1]>0

    def load(self):
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError('symbolic pin journal refused')
        if self.path.exists():
            if self.path.stat().st_size>16_384:
                raise ValueError('pin journal exceeds its bound')
            obj=json.loads(self.path.read_text())
            values=[obj.get('active'),*(obj.get('pending') or [])[:30]]
            self.pending.update(tuple(x) for x in values if self.valid_pair(x))
        # A previous process does not own a currently running media stream.
        self.active=None
        self.save()

    def save(self):
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError('symbolic pin journal refused')
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        payload={'active':self.active,'pending':sorted(self.pending)[:30]}
        fd,name=tempfile.mkstemp(prefix='.pin65-',dir=self.path.parent)
        try:
            with os.fdopen(fd,'w') as f:
                json.dump(payload,f)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(name,0o600)
            os.replace(name,self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    async def warn(self, exc):
        self.r.index.capture('music.pin',exc,self.m.chat_id)
        if self.closed or time.monotonic()-self.last_warning<120:
            return
        self.last_warning=time.monotonic()
        try:
            await self.r.bot.send_message(self.m.chat_id,
                'Track sent; pinning could not be confirmed.')
        except Exception as error:
            self.r.index.capture('music.pin_notice',error,self.m.chat_id)

    async def bind(self, track, message):
        if not self.started:
            await self.start()
        sender=getattr(message,'from_user',None)
        mid=getattr(message,'message_id',None)
        chat=getattr(message,'chat_id',None)
        if (not self.live(track) or chat!=self.m.chat_id or not isinstance(mid,int) or
                mid<=0 or not sender or sender.id!=self.r.bot.id or not sender.is_bot):
            return False
        pair=(chat,mid)
        async with self.lock:
            if not self.live(track):
                return False
            if self.mode=='legacy':
                obj=self.legacy
                async with obj._lock:
                    if not self.live(track) or self.screen_notice() is not None or obj._kind=='screen':
                        return False
                    if (obj._chat,obj._id,obj._kind)==(chat,mid,'play'):
                        return True
                    if time.monotonic()<obj._disabled_until:
                        return False
                    await obj._forget()
                    if not self.live(track):
                        return False
                    # If acknowledgement is lost, startup/retry removes only
                    # this remembered bot message. Successful pins are removed
                    # from pending before the retry worker can acquire the lock.
                    obj._pending_unpins.add(pair)
                    obj._save()
                    ok=await obj._pin(chat,mid,'play')
                    if ok:
                        obj._pending_unpins.discard(pair)
                        obj._save()
                        if not self.live(track):
                            await obj._forget()
                            return False
                    else:
                        await self.warn('Telegram did not confirm the music pin')
                    return ok
            if self.mode!='own':
                return False
            if self.active==pair:
                return True
            if self.active:
                self.pending.add(self.active)
            self.active=None
            self.pending.add(pair)
            await asyncio.to_thread(self.save)
            if not self.live(track):
                self.pending.discard(pair)
                await asyncio.to_thread(self.save)
                self.schedule_tick()
                return False
            try:
                async with asyncio.timeout(12):
                    confirmed=await self.r.bot.pin_chat_message(chat_id=chat,message_id=mid,
                                                                disable_notification=True)
                if confirmed is not True:
                    raise ValueError('Telegram did not confirm the music pin')
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.warn(exc)
                return False
            self.pending.discard(pair)
            self.active=pair
            if not self.live(track):
                self.pending.add(pair)
                self.active=None
            await asyncio.to_thread(self.save)
            self.schedule_tick()
            return self.active==pair

    async def clear(self, expected_track=None):
        if not self.started:
            return
        async with self.lock:
            if expected_track is not None and self.m.current is not expected_track:
                return
            if self.mode=='legacy':
                async with self.legacy._lock:
                    if expected_track is not None and self.m.current is not expected_track:
                        return
                    if self.legacy._kind=='play':
                        await self.legacy._forget()
            elif self.mode=='own' and self.active:
                self.pending.add(self.active)
                self.active=None
                await asyncio.to_thread(self.save)

    async def tick(self, force=False):
        if not self.started or self.mode=='unsupported':
            return
        if self.mode=='legacy':
            module=sys.modules.get(type(self.legacy).__module__)
            enabled=getattr(module,'enabled',None)
            if callable(enabled) and not enabled() and self.screen_notice() is not None:
                return
            await self.legacy.check_once()
            await self.legacy._retry_pending()
            return
        if self.m.current is None and not self.m.queue:
            await self.clear()
        async with self.lock:
            if not self.pending:
                return
            if not force and time.monotonic()-self.last_retry<30:
                return
            self.last_retry=time.monotonic()
            for pair in list(self.pending)[:3]:
                if pair==self.active:
                    continue
                try:
                    async with asyncio.timeout(10):
                        await self.r.bot.unpin_chat_message(chat_id=pair[0],message_id=pair[1])
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    text=str(exc).lower()
                    if 'not pinned' not in text and 'message to unpin not found' not in text:
                        self.r.index.capture('music.unpin',exc,pair[0])
                        continue
                self.pending.discard(pair)
            await asyncio.to_thread(self.save)

    def schedule_tick(self):
        if self.closed or not self.started:
            return
        if self.tick_job is None or self.tick_job.done():
            self.tick_job=self.spawn(self.tick(),'behanc65_pin_tick')

    async def close(self):
        if self.closed:
            return
        self.closed=True
        if self.watch_job:
            self.watch_job.cancel()
            await asyncio.gather(self.watch_job,return_exceptions=True)
        if self.tick_job and not self.tick_job.done():
            await asyncio.gather(self.tick_job,return_exceptions=True)
        await self.clear()
        if self.mode=='own':
            await self.tick(force=True)
        for obj,name,before,after in reversed(self.patches):
            if getattr(obj,name) is after:
                setattr(obj,name,before)
