"""Conservative maintenance: known disposable artifacts only, no database deletion."""
from __future__ import annotations
from pathlib import Path
import os
import re
import shutil
import time

# These names are emitted by the known BEHANC media/STR temporary pipelines.
MEDIA_TEMP = re.compile(r'^(?:music|screen)_[A-Za-z0-9_-]{6,12}$')
STR_TEMP = re.compile(r'^str29_[A-Za-z0-9_-]{6,12}$')
AGE_SECONDS = 48 * 3600
MAX_TARGETS = 12
MAX_FILES_PER_TARGET = 512
MAX_TOTAL_BYTES = 512 * 1024 * 1024


def _safe_tree(p: Path, now: float, root: Path):
    """Refuse links, recent descendants, unexpected hierarchy, and huge trees."""
    if p.is_symlink() or not p.is_dir() or p.parent not in (root/'data', root/'data'/'str29_tmp'):
        return None
    if now-p.stat().st_mtime < AGE_SECONDS:
        return None
    used = files = 0
    for directory, subdirs, names in os.walk(p, followlinks=False):
        for name in subdirs+names:
            child=Path(directory)/name
            if child.is_symlink(): return None
            st=child.stat(follow_symlinks=False)
            if now-st.st_mtime < AGE_SECONDS: return None
            files+=1
            if files > MAX_FILES_PER_TARGET: return None
            if child.is_file(): used += st.st_size
    return used


def plan(root: Path, now: float | None = None):
    root = Path(root).resolve(strict=True)
    now = time.time() if now is None else now
    data = root/'data'
    if data.is_symlink() or not data.is_dir(): return []
    matches=[]
    for parent, pattern in ((data, MEDIA_TEMP), (data/'str29_tmp', STR_TEMP)):
        if parent.is_symlink() or not parent.is_dir():continue
        for item in sorted(parent.iterdir()):
            if len(matches)>=MAX_TARGETS: break
            if not pattern.fullmatch(item.name):continue
            try:
                size=_safe_tree(item,now,root)
                if size is None:continue
                if sum(v for _,v in matches)+size > MAX_TOTAL_BYTES:break
                matches.append((item,size))
            except (OSError,ValueError):continue
    return matches


def remove(root: Path, candidates, *, media_active: bool):
    """Revalidate on deletion; do not follow symlinks or leave project root."""
    root=Path(root).resolve(strict=True)
    summary={'removed':0,'candidate_bytes':0,'skipped':0,'failed':0}
    if media_active:
        summary['skipped']=len(candidates)
        return summary
    for path, estimated_size in candidates:
        try:
            # Never trust a path supplied by an external caller or previous plan.
            if path.parent not in (root/'data',root/'data'/'str29_tmp'):
                summary['skipped']+=1;continue
            match=MEDIA_TEMP if path.parent==root/'data' else STR_TEMP
            if not match.fullmatch(path.name):
                summary['skipped']+=1;continue
            if _safe_tree(path,time.time(),root) is None:
                summary['skipped']+=1;continue
            shutil.rmtree(path)
            summary['removed']+=1
            summary['candidate_bytes']+=estimated_size
        except OSError:
            summary['failed']+=1
    return summary
