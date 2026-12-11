"""Conservative, bounded cleanup of proven temporary media. Standard library only."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import time

MARKER = '.behanc-temp63.json'
MEDIA_NAME = re.compile(r'^(?:music_delivery_|screen_inbox_|link_delivery_|screen_|music_)[a-z0-9_]{8}$')
AUDIO_NAME = re.compile(r'^at(?:59[0-9]?|59[0-9]_[0-9])?_[a-z0-9_]{8}$')
MEDIA_EXT = frozenset({'.mp3','.mp4','.m4a','.webm','.opus','.ogg','.aac','.wav','.flac',
    '.jpg','.jpeg','.png','.webp','.gif','.mkv','.mov','.mpeg','.ts','.m3u8','.part','.tmp','.ytdl'})
PROTECTED = re.compile(r'(?:\.session(?:[.-]|$)|\.sqlite|\.db(?:[.-]|$)|^\.env|^config(?:\.|$)|^settings(?:\.|$))', re.I)
OBSERVE_SECONDS = 1800
MARKED_AGE = 48*3600
LEGACY_AGE = 48*3600
MAX_ENTRIES = 3000
MAX_DEPTH = 7
_INTERNAL = threading.local()


class Skip(Exception):
    pass


def empty():
    return {'candidates':0,'eligible':0,'removed':0,'bytes_freed':0,'skipped':0,
            'protected':0,'scanned_entries':0,'errors':0,'limited':False}


def identity(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def open_dir(path, *, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    if not hasattr(_INTERNAL, 'fds'):
        _INTERNAL.fds = set()
    _INTERNAL.fds.add(fd)
    return fd


def close_dir(fd):
    getattr(_INTERNAL, 'fds', set()).discard(fd)
    os.close(fd)


def within(path, root):
    try:
        return Path(path).is_relative_to(root)
    except (TypeError, ValueError):
        return False


def roots(data):
    return ((data, 'media'), (data/'auto_transcribe_tmp', 'audio'))


def classify(path, data):
    path, data = Path(path), Path(data)
    if path.parent == data and MEDIA_NAME.fullmatch(path.name):
        return 'media'
    if path.parent == data/'auto_transcribe_tmp' and AUDIO_NAME.fullmatch(path.name):
        return 'audio'
    return None


def mark(path, data):
    """Mark only newly-created, known tempfile locations; never adopt user folders."""
    path = Path(path)
    if not classify(path, data) or path.is_symlink():
        return False
    fd = open_dir(path)
    try:
        st = os.fstat(fd)
        payload = json.dumps({'kind':'behanc-temp63','device':st.st_dev,'inode':st.st_ino,
                              'created_at':int(time.time())}).encode()
        handle = os.open(MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        with os.fdopen(handle, 'wb') as stream:
            stream.write(payload)
        return True
    finally:
        close_dir(fd)


def marker_valid(fd, root_stat):
    try:
        handle = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    except FileNotFoundError:
        return False
    with os.fdopen(handle, 'rb') as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 or st.st_nlink != 1:
            raise Skip('invalid marker')
        try:
            value = json.loads(stream.read(1025))
        except (ValueError, UnicodeDecodeError):
            raise Skip('invalid marker') from None
    if not isinstance(value, dict) or value.get('kind') != 'behanc-temp63' or value.get('device') != root_stat.st_dev or value.get('inode') != root_stat.st_ino:
        raise Skip('marker identity changed')
    return True


def permitted_file(name, kind):
    if name == MARKER:
        return True
    if PROTECTED.search(name):
        return False
    if kind == 'audio' and name in ('whisper_result.json','whisper_result.txt','whisper_result.srt','whisper_result.vtt'):
        return True
    return Path(name).suffix.lower() in MEDIA_EXT or bool(re.fullmatch(r'(?:voice|track|video)(?:\.f\d+)?\.(?:m4a|mp3|webm|opus|ogg|mp4|aac|wav|flac)\.part-Frag\d+', name))


def inspect_tree(fd, kind, cutoff, budget, stop, *, depth=0, relative=''):
    """Return a stable tree signature without following links or reading media bytes."""
    if depth > MAX_DEPTH or stop.is_set() or time.monotonic() > budget['deadline']:
        raise Skip('scan budget')
    root_stat = os.fstat(fd)
    if max(root_stat.st_mtime, root_stat.st_ctime) > cutoff:
        raise Skip('recent metadata')
    rows = [(relative, identity(root_stat))]
    total = 0
    proof = False
    with os.scandir(fd) as entries:
        for entry in entries:
            budget['entries'] += 1
            if budget['entries'] > MAX_ENTRIES or stop.is_set() or time.monotonic() > budget['deadline']:
                raise Skip('scan budget')
            name = entry.name
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if max(st.st_mtime, st.st_ctime) > cutoff or st.st_dev != root_stat.st_dev:
                raise Skip('recent metadata or mount')
            rel = relative + '/' + name
            if stat.S_ISDIR(st.st_mode):
                if not re.fullmatch(r'(?:item_\d{3}(?:_video_\d{3})?|gallery_\d{3})', name):
                    raise Skip('unknown subdirectory')
                child = open_dir(name, dir_fd=fd)
                try:
                    if identity(os.fstat(child)) != identity(st):
                        raise Skip('directory changed')
                    child_rows, size, known = inspect_tree(child, kind, cutoff, budget, stop, depth=depth+1, relative=rel)
                    rows.extend(child_rows)
                    total += size
                    proof = proof or known
                finally:
                    close_dir(child)
            elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and permitted_file(name, kind):
                rows.append((rel, identity(st)))
                if name != MARKER:
                    total += st.st_size
                    if re.fullmatch(r'(?:voice|track|video|image)\.[A-Za-z0-9_.-]+', name) or (kind == 'audio' and name == 'speech.wav'):
                        proof = True
            else:
                raise Skip('protected, linked or unknown file')
    return rows, total, proof


def signature(rows):
    return hashlib.sha256(json.dumps(sorted(rows), separators=(',',':')).encode()).hexdigest()


def protected(candidate, active):
    return any(within(path, candidate) or within(candidate, path) for path in active)


def remove_tree(fd, expected, stop, *, relative=''):
    """Unlink through directory descriptors, checking every recorded inode first."""
    freed = 0
    with os.scandir(fd) as entries:
        names = [e.name for e in entries]
    for name in names:
        if stop.is_set():
            raise Skip('stopping')
        rel = relative + '/' + name
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if rel not in expected or identity(st) != expected[rel]:
            raise Skip('file changed before deletion')
        if stat.S_ISDIR(st.st_mode):
            child = open_dir(name, dir_fd=fd)
            try:
                if identity(os.fstat(child)) != expected[rel]:
                    raise Skip('directory replaced')
                freed += remove_tree(child, expected, stop, relative=rel)
            finally:
                close_dir(child)
            # Contents were removed by us, so only inode/device/type remain stable.
            check = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (check.st_dev, check.st_ino) != (st.st_dev, st.st_ino):
                raise Skip('directory replaced')
            os.rmdir(name, dir_fd=fd)
        elif stat.S_ISREG(st.st_mode):
            os.unlink(name, dir_fd=fd)
            if name != MARKER:
                freed += st.st_size
        else:
            raise Skip('unexpected file kind')
    return freed


def process_paths(data, *, proc=Path('/proc'), seconds=1.0):
    """Verify our process and descendants; protect readable external references too."""
    deadline = time.monotonic() + seconds
    result, known, records = set(), set(), {}
    pid = os.getpid()
    required = set()
    try:
        # PRoot and PID namespaces may expose /proc using a different PID
        # numbering from os.getpid(). /proc/self remains authoritative.
        own = proc/'self'
        own_status = (own/'status').read_text()
        pid = int(re.search(r'^Pid:\s+(\d+)', own_status, re.M)[1])
        required.add(pid)
        own_uid = int(re.search(r'^Uid:\s+(\d+)', own_status, re.M)[1])
        for task in (own/'task').iterdir():
            try:
                required.update(int(x) for x in (task/'children').read_text().split())
            except FileNotFoundError:
                continue
        for item in proc.iterdir():
            if not item.name.isdecimal():
                continue
            if time.monotonic() > deadline:
                return result, False
            try:
                text = (item/'status').read_text()
                uid = int(re.search(r'^Uid:\s+(\d+)', text, re.M)[1])
                parent = int(re.search(r'^PPid:\s+(\d+)', text, re.M)[1])
                if uid == own_uid:
                    records[int(item.name)] = (item, parent)
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
        records[pid] = (own, int(re.search(r'^PPid:\s+(\d+)', own_status, re.M)[1]))
        changed = True
        while changed:
            before = len(required)
            required.update(p for p, (_, parent) in records.items() if parent in required)
            changed = len(required) != before
        budget = 0
        for number, (item, _) in records.items():
            try:
                paths = [os.readlink(item/'cwd')]
                with os.scandir(item/'fd') as entries:
                    for entry in entries:
                        if number == pid and int(entry.name) in getattr(_INTERNAL, 'fds', ()):
                            continue
                        budget += 1
                        if budget > 8192 or time.monotonic() > deadline:
                            return result, False
                        try:
                            paths.append(os.readlink(entry.path))
                        except FileNotFoundError:
                            continue
                raw = (item/'cmdline').read_bytes()[:65536].decode('utf-8','replace')
                paths.extend(raw.split('\0'))
                for path in paths:
                    path = path.removeprefix('file:')
                    if path.endswith(' (deleted)'):
                        continue
                    if within(path, data) and Path(path) != data:
                        result.add(Path(path))
                known.add(number)
            except (FileNotFoundError, ProcessLookupError):
                # A process that exited does not retain a live file reference.
                if not item.exists():
                    known.add(number)
            except PermissionError:
                if number in required:
                    return result, False
        return result, required.issubset(known)
    except (OSError, ValueError, TypeError, AttributeError):
        return result, False


def sweep(data, observed, *, delete=False, now=None, active=(), stop=None, resource_reader=process_paths):
    """Two unchanged observations, retention and live-reference checks are mandatory."""
    data = Path(data)
    result = empty()
    future = {}
    stop = stop or threading.Event()
    now = time.time() if now is None else float(now)
    if not hasattr(os, 'O_NOFOLLOW') or os.unlink not in os.supports_dir_fd:
        result['errors'] += 1
        return result, future
    if not data.is_dir() or any(p.is_symlink() for p in (data, *data.parents)):
        result['errors'] += 1
        return result, future
    budget = {'entries':0, 'deadline':time.monotonic()+2.0}
    live, verified = resource_reader(data)
    active = set(map(Path, active)) | live
    if not verified:
        result['errors'] += 1
        return result, observed
    for base, kind in roots(data):
        if stop.is_set() or time.monotonic() > budget['deadline']:
            result['limited'] = True
            break
        try:
            parent_fd = open_dir(base)
        except FileNotFoundError:
            continue
        except OSError:
            result['errors'] += 1
            continue
        try:
            with os.scandir(parent_fd) as entries:
                names = []
                for entry in entries:
                    budget['entries'] += 1
                    if budget['entries'] > MAX_ENTRIES:
                        result['limited'] = True
                        break
                    if (MEDIA_NAME if kind == 'media' else AUDIO_NAME).fullmatch(entry.name):
                        names.append(entry.name)
            for name in sorted(names):
                candidate = base/name
                key = candidate.relative_to(data).as_posix()
                if protected(candidate, active):
                    result['protected'] += 1
                    continue
                fd = None
                try:
                    fd = open_dir(name, dir_fd=parent_fd)
                    top = os.fstat(fd)
                    marked = marker_valid(fd, top)
                    age = MARKED_AGE if marked else LEGACY_AGE
                    rows, size, proof = inspect_tree(fd, kind, now-age, budget, stop)
                    if not marked and not proof:
                        raise Skip('legacy ownership not established')
                    sig = signature(rows)
                    before = observed.get(key, {})
                    first = before.get('first', now) if before.get('signature') == sig else now
                    if not isinstance(first, (int, float)) or not math.isfinite(first) or first > now:
                        first = now
                    future[key] = {'signature':sig,'first':first}
                    result['candidates'] += 1
                    if now-first < OBSERVE_SECONDS:
                        continue
                    result['eligible'] += 1
                    if not delete:
                        continue
                    if result['removed'] >= 10 or (result['bytes_freed'] and result['bytes_freed']+size > 1024**3):
                        result['limited'] = True
                        continue
                    # Refresh live references and the entire signature immediately
                    # before unlinking; an open handle is sufficient to skip it.
                    fresh, ok = resource_reader(data)
                    if not ok or protected(candidate, active | fresh):
                        result['protected'] += 1
                        continue
                    recheck, _, _ = inspect_tree(fd, kind, now-age, budget, stop)
                    if signature(recheck) != sig or identity(os.stat(name, dir_fd=parent_fd, follow_symlinks=False)) != identity(top):
                        raise Skip('candidate changed')
                    freed = remove_tree(fd, dict(rows), stop)
                    current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if (current.st_dev, current.st_ino) != (top.st_dev, top.st_ino):
                        raise Skip('candidate replaced')
                    os.rmdir(name, dir_fd=parent_fd)
                    result['removed'] += 1
                    result['bytes_freed'] += freed
                    future.pop(key, None)
                except Skip:
                    result['skipped'] += 1
                    if time.monotonic() > budget['deadline'] or budget['entries'] > MAX_ENTRIES:
                        result['limited'] = True
                except (OSError, ValueError, TypeError):
                    result['errors'] += 1
                finally:
                    if fd is not None:
                        close_dir(fd)
        finally:
            close_dir(parent_fd)
    result['scanned_entries'] = budget['entries']
    return result, dict(list(future.items())[:512])
