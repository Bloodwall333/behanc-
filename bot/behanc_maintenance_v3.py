"""Nonintrusive 300-second maintenance for the existing BEHANC service.

Uses existing cleanup implementation, including its custom no-op delegation.
Never replaces cleanup ownership, opens another Bot API client, or starts polling.
"""
from __future__ import annotations
import asyncio
import inspect
import logging
import time

LOG = logging.getLogger('media_guard.behanc_maintenance_v3')
INTERVAL_SECONDS = 300
DAILY_SECONDS = 86400


def media_active(service):
    """Be conservative when media or queued foreground work is present."""
    try:
        workload = getattr(service, 'workload', None)
        if workload is not None:
            status = workload.status()
            if status.get('busy') or status.get('waiting'):
                return True
        music = getattr(service, 'music', None)
        if music is not None:
            if getattr(music, 'current', None):
                return True
            pending = getattr(music, '_prepare', None)
            if pending is not None and not pending.done():
                return True
        screen = getattr(service, 'screen', None)
        if screen is not None and getattr(screen, 'busy', False):
            return True
        owner = getattr(service, 'call_owner', None)
        if owner is not None and getattr(owner, 'owner', None):
            return True
        return False
    except Exception:
        # Unknown busy state must not turn into destructive cleanup.
        return True


def shared_guard(service):
    lock = getattr(service, '_behanc_clear_v3_lock', None)
    if lock is None:
        lock = asyncio.Lock()
        service._behanc_clear_v3_lock = lock
        service._behanc_clear_v3_cooldown = 0.0
    return lock


def cleanup_compatible(root, *, dry_run=False, scheduled=False):
    """Run only the existing cleanup owner. Do not replace a custom sweeper.

    Older deployments expose clean_orphaned_media(root, older_than=..., now=...)
    while newer ones expose dry_run/max_dirs/max_bytes. Detect what is actually
    supported rather than guessing and swallowing a TypeError from inside cleanup.
    """
    from .temp_cleanup import clean_orphaned_media
    params = inspect.signature(clean_orphaned_media).parameters
    has_var_keyword = any(p.kind == p.VAR_KEYWORD for p in params.values())
    def accepts(name):
        return name in params or has_var_keyword
    # Never call a destructive cleaner to simulate a dry-run.
    if dry_run and not accepts('dry_run'):
        return dict(deleted=0, bytes_freed=0, candidates=0, skipped=0, failed=0,
                    dry_run=True, unsupported_dry_run=True)
    kw = {}
    if accepts('dry_run'):
        kw['dry_run'] = dry_run
    if accepts('older_than'):
        kw['older_than'] = 21600
    if scheduled and accepts('max_dirs'):
        kw['max_dirs'] = 6
    if scheduled and accepts('max_bytes'):
        kw['max_bytes'] = 128 * 1024 * 1024
    result = clean_orphaned_media(root, **kw)
    if not isinstance(result, dict):
        raise TypeError('Cleaner returned an unexpected result type')
    return {
        'deleted': max(0, int(result.get('deleted', 0))),
        'bytes_freed': max(0, int(result.get('bytes_freed', 0))),
        'candidates': max(0, int(result.get('candidates', 0))),
        'skipped': max(0, int(result.get('skipped', 0))),
        'failed': max(0, int(result.get('failed', 0))),
        'dry_run': bool(dry_run),
        'unsupported_dry_run': False,
    }


def _other_maintenance_is_running():
    task = asyncio.current_task()
    for t in asyncio.all_tasks():
        if t is task or t.done():
            continue
        if t.get_name() == 'maintenance_300s':
            return True
    return False


async def periodic(service, *, clock=time.monotonic, sleep=asyncio.sleep,
                   interval=INTERVAL_SECONDS):
    """One task, monotonic cadence. Work is skipped when media is active."""
    if interval <= 0:
        raise ValueError('Invalid interval')
    due = clock() + interval
    last_db_maintenance = clock()
    while True:
        await sleep(max(0.0, due - clock()))
        now = clock()
        due += (1 + int(max(0.0, now - due) // interval)) * interval
        try:
            # The historical staging already has its own 300s task. Never double-run it.
            if _other_maintenance_is_running():
                LOG.info('Existing 300s maintenance found; second loop stopped')
                return
            if media_active(service):
                continue
            guard = shared_guard(service)
            if guard.locked():
                continue
            # Prioritize the deletion worker when its backlog is high.
            db = service.db
            if hasattr(db, 'query'):
                ts = time.time()
                due_row = await db.query(
                    'SELECT COUNT(*) AS n FROM pending WHERE due_at<=? AND next_attempt<=?',
                    (ts, ts), one=True)
                if due_row and due_row['n'] >= 100:
                    continue
            async with guard:
                if media_active(service):
                    continue
                result = await asyncio.to_thread(
                    cleanup_compatible, service.config.data_dir, scheduled=True)
                if result['deleted'] or result['failed']:
                    LOG.info('Maintenance cleanup dirs=%s bytes=%s failures=%s',
                             result['deleted'], result['bytes_freed'], result['failed'])
                # Database maintenance can be heavier: do it no more than daily,
                # only after media/backlog checks and off busy playback paths.
                if now - last_db_maintenance >= DAILY_SECONDS and not media_active(service):
                    await db.maintenance(service.config.retention_days)
                    last_db_maintenance = now
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('Background 300s maintenance failed; next cycle continues')


def start_once(service):
    """Called by Handlers.install inside the already-running service event loop."""
    existing = getattr(service, '_behanc_maintenance_v3_task', None)
    if existing is not None and not existing.done():
        return existing
    if _other_maintenance_is_running():
        return None
    loop = asyncio.get_running_loop()
    task = loop.create_task(periodic(service), name='behanc_maintenance_v3_300s')
    service._behanc_maintenance_v3_task = task
    LOG.info('300-second maintenance scheduled through existing bot runtime')
    return task
