"""Safe, bounded two-pass deletion of known temporary media only.

No DB, session, user media, source code, cache database, zip backup, or vault
content is touched. Never mutate an unknown directory. Runs off the event loop.
"""
from __future__ import annotations
import os
from pathlib import Path
import re
import shutil
import time

PREFIX=re.compile(r'^(?:music_delivery_|screen_inbox_|link_delivery_)[a-zA-Z0-9_-]{4,}$')
MIN_AGE=48*3600
DOUBLE_PASS=30*60


def scan(root:Path,observed:dict,*,delete=False,now=None)->tuple[dict,dict]:
    root=Path(root);now=float(now if now is not None else time.time())
    result={'candidates':0,'eligible':0,'removed':0,'bytes_freed':0,'skipped':0}
    future={}
    if not root.is_dir() or root.is_symlink():return result,future
    for folder in root.iterdir():
        if not PREFIX.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():continue
        try:
            stat=folder.stat(follow_symlinks=False)
            if stat.st_mtime>now-MIN_AGE:continue
            size=0;fresh=False
            for i,p in enumerate(folder.rglob('*')):
                if i>=3000 or p.is_symlink():fresh=True;break
                s=p.stat(follow_symlinks=False)
                if s.st_mtime>now-MIN_AGE or not (p.is_file() or p.is_dir()):fresh=True;break
                if p.is_file():size+=s.st_size
            if fresh:result['skipped']+=1;continue
            result['candidates']+=1
            ident=f'{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}'
            previous=observed.get(folder.name,{});first=previous.get('first',now)
            if previous.get('identity')!=ident:first=now
            future[folder.name]={'identity':ident,'first':first}
            if now-first < DOUBLE_PASS:continue
            result['eligible']+=1
            if not delete:continue
            # Fail closed against replaced/symlinked entries; state still not a lock
            again=folder.stat(follow_symlinks=False)
            if folder.is_symlink() or (again.st_dev,again.st_ino,again.st_mtime_ns)!=(stat.st_dev,stat.st_ino,stat.st_mtime_ns):
                result['skipped']+=1;continue
            shutil.rmtree(folder)
            future.pop(folder.name,None)
            result['removed']+=1;result['bytes_freed']+=size
        except (OSError,ValueError,RuntimeError):result['skipped']+=1
    return result,dict(list(future.items())[:300])
