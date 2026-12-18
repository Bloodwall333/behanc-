"""30-minute bounded cache and temporary-file maintenance; no service reset."""
from __future__ import annotations
import asyncio
from itertools import islice
import logging
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import threading
import time

LOG=logging.getLogger('media_guard.maintenance41')
INTERVAL=1800


def _process_born():
    try:
        fields=Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()
        started=int(fields[19])/os.sysconf('SC_CLK_TCK')
        uptime=float(Path('/proc/uptime').read_text().split()[0])
        # One second of conservative margin protects even earliest staging.
        return time.time()-max(0,uptime-started)-1
    except (OSError,ValueError,IndexError):
        # Unknown lifetime -> no file is proved to predate this process.
        return 0.0


PROCESS_BORN=_process_born()
_STAGING=re.compile(r'^(screen_inbox_|screen_|link_delivery_|large_download_|music_delivery_|music_|fig_)[A-Za-z0-9_-]{6,}$')
_MEDIA={'.jpg','.jpeg','.png','.webp','.gif','.mp4','.webm','.mkv','.mov',
        '.mp3','.opus','.m4a','.aac','.ogg','.flac','.wav','.part','.ytdl','.tmp','.bin'}
_RENDER_LRU={
 'bot.ui.kit':('background',),
}


def prune(mapping, now, *, cap=256):
    """Only registered (monotonic expiry, value) maps; no futures/jobs/usage maps."""
    if not isinstance(mapping,dict):return 0
    removed=0
    for key,value in list(islice(mapping.items(),4096)):
        if (isinstance(value,(tuple,list)) and value and type(value[0]) in (int,float)
            and math.isfinite(value[0]) and value[0]<=now):
            if mapping.get(key) is value:
                mapping.pop(key,None);removed+=1
    for _ in range(min(4096,max(0,len(mapping)-cap))):
        mapping.pop(next(iter(mapping)));removed+=1
    return removed


def prune_memory(service,now=None):
    now=time.monotonic() if now is None else now
    count=0
    # All these schemas were checked in the recovered source.
    for obj,attr,cap in ((getattr(service,'gc',None),'_image_cache',128),
                         (getattr(getattr(service,'automation',None),'content',None),'video_feed_cache',96)):
        value=getattr(obj,attr,None)
        if value is not None:count+=prune(value,now,cap=cap)
    xp=getattr(service,'xp',None)
    cache=getattr(xp,'avatars',None)
    if callable(getattr(cache,'prune',None)):count+=cache.prune(now=now)
    route=sys.modules.get('bot.music_route_v62833')
    if route is not None:count+=prune(getattr(route,'_CACHE',None),now,cap=48)
    return count


def recycle_renderers():
    cleared=0
    for name,attributes in _RENDER_LRU.items():
        module=sys.modules.get(name)
        if module is None:continue
        for attr in attributes:
            function=getattr(module,attr,None)
            clear=getattr(function,'cache_clear',None)
            info=getattr(function,'cache_info',None)
            if callable(clear) and callable(info) and info().currsize:
                clear();cleared+=1
    # Drop cache references only. Images/fonts still referenced by an active
    # renderer stay valid; never close shared PIL objects or browser sessions.
    return cleared


def _parent_fd(base,parts):
    fd=os.dup(base)
    try:
        for part in parts:
            nxt=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            os.close(fd);fd=nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _remove_candidate(root,folder,files,dirs,inode):
    """Anchor every unlink to verified directory descriptors, never symlink parents."""
    rootfd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    folderfd=None
    try:
        folderfd=os.open(folder.name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=rootfd)
        if os.fstat(folderfd).st_ino!=inode:raise OSError('Staging folder changed')
        for path,ino,length,stamp in files:
            rel=path.relative_to(folder)
            fd=_parent_fd(folderfd,rel.parts[:-1])
            try:
                check=os.stat(rel.name,dir_fd=fd,follow_symlinks=False)
                if (not stat.S_ISREG(check.st_mode) or check.st_ino!=ino or
                    check.st_size!=length or check.st_mtime_ns!=stamp):
                    raise OSError('Staging file changed')
                os.unlink(rel.name,dir_fd=fd)
            finally:os.close(fd)
        for directory in sorted(dirs,key=lambda p:len(p.parts),reverse=True):
            rel=directory.relative_to(folder)
            fd=_parent_fd(folderfd,rel.parts[:-1])
            try:os.rmdir(rel.name,dir_fd=fd)
            finally:os.close(fd)
        if os.stat(folder.name,dir_fd=rootfd,follow_symlinks=False).st_ino!=inode:
            raise OSError('Staging folder moved')
        os.rmdir(folder.name,dir_fd=rootfd)
    finally:
        if folderfd is not None:os.close(folderfd)
        os.close(rootfd)


def cleanup(data_dir, *, protected=(), born=None, now=None, dry_run=False, older_than=21600):
    """Only old bot staging folders from before this process; never live media."""
    root=Path(data_dir)
    if older_than<14400:raise ValueError('Temporary media retention must be at least four hours.')
    if not root.is_dir() or root.is_symlink():return {'deleted':0,'bytes_freed':0}
    root=root.resolve()
    now=time.time() if now is None else now
    born=now if born is None else born
    cutoff=min(now-older_than,born)
    protected={Path(p).resolve() for p in protected if p}
    start=time.monotonic();deleted=freed=0;scanned=0
    for folder in root.iterdir():
        if time.monotonic()-start>2 or scanned>=1024 or deleted>=8:break
        scanned+=1
        try:
            meta=folder.lstat()
            if (not _STAGING.fullmatch(folder.name) or not stat.S_ISDIR(meta.st_mode)
                or meta.st_mtime>=cutoff or meta.st_ctime>=born
                or any(p==folder or folder in p.parents or p in folder.parents for p in protected)):
                continue
            files=[];dirs=[];size=0;safe=True
            for base,children,names in os.walk(folder,followlinks=False):
                if time.monotonic()-start>2 or len(files)+len(dirs)>2000:
                    safe=False;break
                for name in children:
                    path=Path(base)/name
                    if path.is_symlink():safe=False;break
                    dirs.append(path)
                if not safe:break
                for name in names:
                    path=Path(base)/name;info=path.lstat()
                    if (not stat.S_ISREG(info.st_mode) or path.suffix.lower() not in _MEDIA
                        or info.st_mtime>=cutoff or info.st_ctime>=born):
                        safe=False;break
                    files.append((path,info.st_ino,info.st_size,info.st_mtime_ns));size+=info.st_size
                if not safe:break
            if not safe:continue
            if not dry_run:
                # Recheck the complete candidate before removing any member.
                for path,ino,length,stamp in files:
                    check=path.lstat()
                    if (not stat.S_ISREG(check.st_mode) or check.st_ino!=ino or
                        check.st_size!=length or check.st_mtime_ns!=stamp):
                        safe=False;break
                if not safe:continue
                _remove_candidate(root,folder,files,dirs,meta.st_ino)
            deleted+=1;freed+=size
        except (OSError,ValueError):
            continue
    return {'deleted':deleted,'bytes_freed':freed}


def active_paths(service):
    out=[]
    for obj,names in ((getattr(service,'music',None),('_folder','_audio_file')),
                      (getattr(service,'screen',None),('_folder','_file','_temp','_local_file'))):
        for name in names:
            value=getattr(obj,name,None)
            if isinstance(value,(str,os.PathLike)):out.append(value)
    return out


class LoopWatch:
    """Capture code locations during a genuine stall; no locals/SQL/user text."""
    def __init__(self):
        self.ident=threading.get_ident()
        self.last=time.monotonic()
        self.stop=threading.Event()
        self.thread=threading.Thread(target=self._watch,name='mg41-loop-watch',daemon=True)
        self.thread.start()

    def beat(self):self.last=time.monotonic()

    def _watch(self):
        notified=0
        while not self.stop.wait(5):
            now=time.monotonic()
            lag=now-self.last
            if lag<8 or now-notified<60:continue
            frame=sys._current_frames().get(self.ident)
            locations=[]
            while frame is not None and len(locations)<10:
                locations.append(f'{Path(frame.f_code.co_filename).name}:{frame.f_lineno}:{frame.f_code.co_name}')
                frame=frame.f_back
            LOG.warning('MG41 loop stalled | heartbeat_age=%.1f | stack=%s',lag,' <- '.join(locations))
            notified=now
            del frame

    async def close(self):
        self.stop.set()
        await asyncio.to_thread(self.thread.join,1)


class Maintenance:
    def __init__(self,service,app):
        self.service=service;self.app=app
        self.born=PROCESS_BORN;self.lock=asyncio.Lock()
        self.watch=LoopWatch()
        self._heartbeat=None
        shared=getattr(getattr(service,'runtime_health',None),'add_listener',None)
        if shared is not None:
            shared(lambda now,lag:self.watch.beat())   # shared 1 s beat replaces the private 2 s task
            self._heartbeat=True

    async def heartbeat(self):
        while True:
            self.watch.beat()
            await asyncio.sleep(2)

    def configure_jobs(self):
        queue=getattr(self.app,'job_queue',None)
        if queue is None:return
        for job in queue.jobs():
            if getattr(job,'name',None)=='chess-notice-maintenance-v62771':
                try:job.job.modify(coalesce=True,max_instances=1,misfire_grace_time=30)
                except Exception as exc:LOG.warning('MG41 scheduler configuration unavailable | error=%s',type(exc).__name__)

    async def cycle(self):
        if self.lock.locked():return
        async with self.lock:
            started=time.monotonic()
            if self._heartbeat is None:
                self._heartbeat=asyncio.create_task(self.heartbeat(),name='mg41_loop_heartbeat')
            self.configure_jobs()
            expired=prune_memory(self.service)
            workload=getattr(self.service,'workload',None)
            screen=getattr(self.service,'screen',None)
            # Reset render resources only while expensive media work is idle.
            busy=bool((screen and getattr(screen,'busy',False)) or
                      (workload and getattr(workload,'foreground',False)))
            released=0 if busy else await asyncio.to_thread(recycle_renderers)
            result=await asyncio.to_thread(cleanup,self.service.config.data_dir,
                protected=active_paths(self.service),born=self.born)
            LOG.info('MG41 maintenance | interval=1800 | expired=%d | renderer_caches=%d | deleted=%d | bytes=%d | elapsed_ms=%d',
                expired,released,result['deleted'],result['bytes_freed'],int((time.monotonic()-started)*1000))

    async def close(self):
        if self._heartbeat not in (None,True):
            self._heartbeat.cancel()
            await asyncio.gather(self._heartbeat,return_exceptions=True)
        await self.watch.close()


def track_task(tasks,coroutine):
    task=asyncio.create_task(coroutine,name='mg41_polling_error')
    tasks.append(task)
    def done(future):
        if future in tasks:tasks.remove(future)
        if not future.cancelled():
            error=future.exception()
            if error is not None:LOG.warning('MG41 error recorder failed | error=%s',type(error).__name__)
    task.add_done_callback(done)
    return task
