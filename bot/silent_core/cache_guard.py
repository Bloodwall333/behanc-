"""Non-destructive default cache/disk audit.

Never touches Telegram sessions, DBs, source trees, live media or call resources.
File cleanup is opt-in and only inside the module-owned cache directory.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import shutil
import time

LOG=logging.getLogger('behanc.silent_core.cache')


class CacheGuard:
    def __init__(self,service):
        self.service=service
        self.data_dir=Path(getattr(service.config,'data_dir','.')).resolve()
        self.owned_cache=self.data_dir/'silent_core'/'cache'

    def disk_free_mib(self)->float:
        return round(shutil.disk_usage(self.data_dir).free/(1024*1024),1)

    def audit(self)->dict:
        total=0
        count=0
        if self.owned_cache.is_dir() and not self.owned_cache.is_symlink():
            for p in self.owned_cache.iterdir():
                if p.is_symlink() or not p.is_file():
                    continue
                try:
                    total+=p.stat().st_size
                    count+=1
                except OSError:
                    continue
        return {'free_mib':self.disk_free_mib(),'owned_cache_files':count,
                'owned_cache_bytes':total,'automatic_cleanup':False}

    def clean(self,*,authorized:bool=False,max_age_seconds:float=43200)->dict:
        if not authorized:
            return {'deleted':0,'bytes_freed':0,'reason':'manual_opt_in_required'}
        if not self.owned_cache.is_dir() or self.owned_cache.is_symlink():
            return {'deleted':0,'bytes_freed':0,'reason':'no_owned_cache'}
        count=0
        size=0
        now=time.time()
        for p in self.owned_cache.iterdir():
            try:
                if not p.is_file() or p.is_symlink() or now-p.stat().st_mtime<max_age_seconds:
                    continue
                n=p.stat().st_size
                p.unlink()
                size+=n
                count+=1
            except OSError:
                pass
        LOG.info('owned_cache_clean deleted=%d bytes=%d',count,size)
        return {'deleted':count,'bytes_freed':size}
