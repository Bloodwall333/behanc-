"""Safe, bounded maintenance. No extra poller, no database writes, no arbitrary cleanup.

This does not delete .mt/.txt, .sqlite/.db, keys, sessions, user media, or logs.
"""
from __future__ import annotations
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler, PrefixHandler, filters

LOG=logging.getLogger('behanc.maintenance48')
RE_TEMP=re.compile(r'^(?:music|screen)_[a-zA-Z0-9_-]{6,12}$')
RE_STR=re.compile(r'^str29_[a-zA-Z0-9_-]{6,12}$')
STATE='.behanc_maintenance_62948'
REMOVED=('doc','search')


def _pid_probe(root):
    matches=[]
    proc=Path('/proc')
    if not proc.is_dir():return []
    for d in proc.iterdir():
        if not d.name.isdecimal() or int(d.name)==os.getpid():continue
        try:
            raw=(d/'cmdline').read_bytes()[:2048].replace(b'\0',b' ').decode('utf8','ignore')
            cwd=os.readlink(d/'cwd')
            if ('python' in raw or 'bash' in raw) and (
                cwd==str(root) or str(root) in raw) and any(x in raw for x in (
                    ' -m bot','bot.__main__','bot/__main__.py','start_resilient','start_supervised')):
                matches.append(int(d.name))
        except (OSError,PermissionError,ValueError):pass
    return sorted(matches)


def _fopen_refs(path):
    """Conservative: if /proc/fd is unreadable, block deletion entirely."""
    proc=Path('/proc')
    if not proc.is_dir():return True
    active=0
    for directory in proc.iterdir():
        if not directory.name.isdecimal():continue
        fd=directory/'fd'
        try:entries=list(fd.iterdir())
        except (OSError,PermissionError):return True
        for e in entries[:512]:
            try:
                dest=os.readlink(e)
                if dest==str(path) or dest.startswith(str(path)+'/'):return True
            except (OSError,PermissionError):continue
        active+=1
        if active>500:break
    return False


def _old_tree(path,now,age):
    try:
        if path.is_symlink() or not path.is_dir() or now-path.stat().st_mtime<age:return False
        files=0
        for d,dirs,names in os.walk(path,followlinks=False):
            for name in dirs+names:
                p=Path(d)/name
                if p.is_symlink() or now-p.stat().st_mtime<age:return False
                files+=1
                if files>512:return False
        return True
    except OSError:return False


def _report(root,active,queue=0):
    now=time.time()
    data=root/'data'
    keep=[]
    if data.is_dir():
        for folder in (data,data/'str29_tmp'):
            if not folder.is_dir() or folder.is_symlink():continue
            for item in folder.iterdir():
                if (folder==data and RE_TEMP.fullmatch(item.name)) or (
                        folder.name=='str29_tmp' and RE_STR.fullmatch(item.name)):
                    try:keep.append((item, int(item.stat().st_size), item.stat().st_mtime))
                    except OSError:continue
                if len(keep)>=256:break
    garbage=[]
    for p,_,mtime in keep:
        if _old_tree(p,now,48*3600):
            garbage.append(p)
    removed=[]
    if not active:
        for p in garbage[:4]:
            if _fopen_refs(p):continue
            try:
                shutil.rmtree(p)
                removed.append(p.name)
            except OSError as exc:
                LOG.warning('JANITOR48 cleanup denied path=%s type=%s',p.name,type(exc).__name__)
    candidates=[]
    # Audit only; no extension-based removal. Never read contents.
    for p in root.glob('*'):
        if p.is_file() and p.suffix.lower() in ('.mt','.txt'):
            candidates.append({'filename':p.name[:128],'bytes':p.stat().st_size})
            if len(candidates)>=50:break
    return {'at':datetime.now(timezone.utc).isoformat(),'active_media':bool(active),
            'queue_depth':max(0,int(queue)),'duplicate_processes':_pid_probe(root),
            'stale_dirs_found':len(garbage),'stale_dirs_deleted':removed,
            'text_or_mt_review_only':candidates,'deletes_db_or_sessions':False}


def _save_report(root,report):
    dest=root/STATE
    dest.mkdir(mode=0o700,exist_ok=True)
    if dest.is_symlink():raise OSError('maintenance state symlink not allowed')
    path=dest/('report_'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'.json')
    # Handle same-second runs without overwriting previous audit.
    if path.exists():path=dest/('report_'+str(time.time_ns())+'.json')
    text=json.dumps(report,ensure_ascii=False,indent=2)
    path.write_text(text+'\n',encoding='utf-8')
    path.chmod(0o600)
    old=sorted(dest.glob('report_*.json'),key=lambda p:p.name)
    for obsolete in old[:-7]:
        if obsolete.is_file() and not obsolete.is_symlink():obsolete.unlink()


async def _job(context):
    service=context.job.data
    state=getattr(service,'s',service)
    active=bool(getattr(getattr(state,'music',None),'current',None) or
                getattr(getattr(state,'screen',None),'busy',False) or
                getattr(getattr(service,'behanc_str29',None),'jobs',None))
    queue=getattr(getattr(service,'app',None),'update_queue',None)
    depth=queue.qsize() if queue is not None else 0
    try:
        report=await asyncio.to_thread(_report,Path(state.config.data_dir).parent,active,depth)
        await asyncio.to_thread(_save_report,Path(state.config.data_dir).parent,report)
        LOG.info('JANITOR48 active=%s stale=%s removed=%s pending=%s duplicate_pids=%d',
                 active,report['stale_dirs_found'],len(report['stale_dirs_deleted']),depth,
                 len(report['duplicate_processes']))
    except Exception as exc:
        LOG.warning('JANITOR48 check failed type=%s',type(exc).__name__)



async def _autoclear(context):
    """Every 30 min: stale temp files, avatar cache cap, log trim, memory release."""
    service=context.job.data
    state=getattr(service,'s',service)
    busy=bool(getattr(getattr(state,'music',None),'current',None) or
              getattr(getattr(state,'screen',None),'busy',False) or
              getattr(getattr(service,'behanc_str29',None),'jobs',None))
    try:
        from ..temp_cleanup import sweep
        from ..native_avatar_v62881 import _prune
        import gc
        cfg=state.config
        result=await asyncio.to_thread(sweep,cfg.data_dir,getattr(cfg,'log_dir',None),busy=busy)
        _prune()
        collected=await asyncio.to_thread(gc.collect)
        LOG.info('AUTOCLEAR removed=%d freed_kb=%d gc=%d busy=%s',
                 result['deleted'],result['bytes_freed']//1024,collected,busy)
    except Exception as exc:
        LOG.warning('AUTOCLEAR failed type=%s',type(exc).__name__)


def _duplicate_handler_counts(app):
    """Read-only telemetry; no arbitrary removal of live handlers."""
    seen=set(); duplicates=0; total=0
    for group,handlers in list(getattr(app,'handlers',{}).items()):
        for handler in list(handlers):
            total+=1
            cb=getattr(handler,'callback',None)
            bound=getattr(cb,'__func__',cb)
            owner=getattr(cb,'__self__',None)
            sig=(group,type(handler).__name__,id(bound),id(owner))
            if sig in seen:duplicates+=1
            seen.add(sig)
    return total,duplicates


async def _health_job(context):
    service=context.job.data
    app=getattr(service,'app',None)
    if app is None:return
    queue=getattr(app,'update_queue',None)
    try:depth=queue.qsize() if queue is not None else 0
    except (AttributeError,TypeError,ValueError):depth=0
    count,duplicates=_duplicate_handler_counts(app)
    updater=getattr(app,'updater',None)
    running=bool(getattr(updater,'running',False)) if updater else None
    if depth>150 or duplicates or running is False:
        LOG.warning('HEALTH48 polling=%s queue=%d handlers=%d duplicates=%d',running,depth,count,duplicates)
    else:
        LOG.info('HEALTH48 polling=%s queue=%d handlers=%d duplicates=%d',running,depth,count,duplicates)


def install(obj):
    """Called from existing v64 startup registration; adds no polling worker."""
    if getattr(obj,'_maintenance_62948',False):return False
    app=obj.r.app
    # Reject only the two explicitly retired commands; no broad text interception.
    import re
    pattern=r'^[/.](?:doc|search)(?:@[A-Za-z0-9_]{5,32})?(?:\s|$)'
    async def retired(update,context):
        raise ApplicationHandlerStop
    blocker=MessageHandler(filters.TEXT & filters.Regex(pattern),retired,block=True)
    app.add_handler(blocker,group=-1_000_010)
    obj._maintenance_62948=True
    # Delete visible labels, but keep unrelated utility imports and recent plugins.
    try:
        from bot.behanc_v62862 import commands
        for n in REMOVED:commands.DESCRIPTIONS.pop(n,None)
    except (ImportError,AttributeError):pass
    try:
        from bot.final_core_v62775 import menus
        for attribute in ('MEMBER','ADMIN','SENSITIVE'):
            value=getattr(menus,attribute,None)
            if isinstance(value,tuple):setattr(menus,attribute,tuple(x for x in value if x not in REMOVED))
            elif isinstance(value,frozenset):setattr(menus,attribute,value.difference(REMOVED))
        for n in REMOVED:menus.DESCRIPTIONS.pop(n,None)
    except (ImportError,AttributeError):pass
    jq=getattr(app,'job_queue',None)
    if jq is not None:
        if not jq.get_jobs_by_name('behanc_janitor_62948'):
            jq.run_repeating(_job,interval=3600,first=900,data=obj.r,
                             name='behanc_janitor_62948',job_kwargs={'max_instances':1,'coalesce':True})
        if not jq.get_jobs_by_name('behanc_autoclear'):
            jq.run_repeating(_autoclear,interval=1800,first=600,data=obj.r,
                             name='behanc_autoclear',job_kwargs={'max_instances':1,'coalesce':True})
    else:
        LOG.warning('JANITOR48 no JobQueue; maintenance can run through manual CLI')
    LOG.info('MAINTENANCE48 activated; explicit commands only; /doc and /search retired')
    return True
