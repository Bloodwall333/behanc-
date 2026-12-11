"""One lifecycle attachment, reusing maintenance63 whenever it is installed."""
from __future__ import annotations
import asyncio
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time

from . import menus

LOG = logging.getLogger('behanc.consolidated')


def legacy_cleanup(*args, **kwargs):
    """Age-only legacy callers are retained as non-deleting compatibility API."""
    return {'deleted': 0, 'bytes_freed': 0}


class Coordinator:
    def __init__(self, app, service):
        self.app, self.s = app, service
        self.closed = False
        self.task = None
        self.worker = None
        self.stop = threading.Event()

    def busy(self):
        screen, music = getattr(self.s, 'screen', None), getattr(self.s, 'music', None)
        if bool(getattr(screen, 'busy', False)) or getattr(screen, '_pending_upload_dir', None):
            return True
        if getattr(music, 'current', None) is not None or bool(getattr(music, 'queue', None)):
            return True
        return any(not task.done() and any(word in task.get_name().lower()
                   for word in ('download', 'transcrib', 'transfer', 'str_conversion'))
                   for task in asyncio.all_tasks())

    async def run(self):
        await asyncio.sleep(60)
        while not self.closed:
            base = getattr(self.s, 'behanc62', None)
            existing = getattr(base, 'maintenance63', None) if base else None
            if existing is not None:
                # Its original lifecycle owns start/stop. Do not schedule a
                # second sweep, even if it is intentionally disabled by owner.
                return
            if not self.busy():
                try:
                    self.worker = asyncio.create_task(asyncio.to_thread(self.sweep), name='behanc_temp_sweep')
                    await asyncio.shield(self.worker)
                except Exception as error:
                    LOG.warning('Maintenance deferred: %s', type(error).__name__)
            await asyncio.sleep(1800)

    def sweep(self):
        from . import tempfiles
        data = Path(self.s.config.data_dir)
        folder = data / 'behanc_consolidated'
        if folder.is_symlink() or data.is_symlink():
            raise ValueError('Symbolic maintenance path')
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / 'observations.json'
        previous = {}
        if path.is_symlink():
            raise ValueError('Symbolic maintenance state')
        if path.is_file() and path.stat().st_size <= 200000:
            previous = json.loads(path.read_text('utf-8')).get('observed', {})
        result, future = tempfiles.sweep(data, previous, delete=True, stop=self.stop)
        descriptor, temporary = tempfile.mkstemp(prefix='maintenance-', dir=folder)
        try:
            with os.fdopen(descriptor, 'w') as stream:
                json.dump({'observed': future, 'last': result, 'at': time.time()}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        if result.get('removed'):
            LOG.info('Maintenance removed %d recognized temporary folders; %d bytes', result['removed'], result['bytes_freed'])
        return result

    async def close(self):
        self.closed = True
        self.stop.set()
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.worker and not self.worker.done():
            await asyncio.shield(self.worker)


async def start(app, service):
    current = getattr(service, 'behanc_consolidated', None)
    if current is not None:
        return current
    current = Coordinator(app, service)
    service.behanc_consolidated = current
    menus.bind(app)
    registry = menus.snapshot(app)
    def save_commands():
        root = Path(__file__).resolve().parents[2]
        folder = root / '.behanc_consolidated'
        if folder.is_symlink():
            raise ValueError('Symbolic registry directory')
        folder.mkdir(mode=0o700, exist_ok=True)
        target = folder / 'commands.json'
        if target.is_symlink():
            raise ValueError('Symbolic registry file')
        descriptor, temporary = tempfile.mkstemp(prefix='commands-', dir=folder)
        try:
            with os.fdopen(descriptor, 'w') as stream:
                json.dump(registry, stream, ensure_ascii=False, indent=2)
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
    try:
        await asyncio.to_thread(save_commands)
    except (OSError, ValueError) as error:
        LOG.warning('Command inventory could not be saved: %s', type(error).__name__)
    current.task = asyncio.create_task(current.run(), name='behanc_consolidated_maintenance')
    LOG.info('Consolidation active; original polling and voice session retained')
    return current


async def close(service):
    current = getattr(service, 'behanc_consolidated', None)
    if current:
        await current.close()
