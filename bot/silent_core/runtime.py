"""BEHANC v6.29.28: lightweight lifecycle hooks, no new polling process."""
from __future__ import annotations

import asyncio
import logging

from .cache_guard import CacheGuard
from .mtproto_guard import MTProtoGuard
from .playcard import PlayCardAnnouncer, install_handlers
from .runtime_guard import RuntimeGuard

LOG=logging.getLogger('behanc.silent_core')


class SilentCore:
    def __init__(self,app,service):
        self.app=app
        self.service=service
        self.runtime_guard=RuntimeGuard(service)
        self.mtproto_guard=MTProtoGuard(service)
        self.cache_guard=CacheGuard(service)
        self.playcard=PlayCardAnnouncer(app,service)
        self.tasks=set()
        self._started=False

    def _spawn(self,name,coro):
        task=asyncio.create_task(coro,name=name)
        self.tasks.add(task)
        self.runtime_guard._own_tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def audit_loop(self):
        while True:
            try:
                snapshot=self.cache_guard.audit()
                if snapshot['free_mib']<256:
                    LOG.warning('disk free space low: %s MiB',snapshot['free_mib'])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning('cache audit failed type=%s',type(exc).__name__)
            await asyncio.sleep(1800)

    def start(self):
        if self._started:
            return 'already_started'
        play_state=install_handlers(self.app,self.service,self.playcard)
        from ..behanc_musictools import install as _musictools_install
        _musictools_install(self.app,self.service)
        # Monitoring is isolated, bounded and cannot restart MTProto or delete files.
        self._spawn('silent_core_runtime_guard',self.runtime_guard.run())
        self._spawn('silent_core_mtproto_guard',self.mtproto_guard.run())
        self._spawn('silent_core_cache_audit',self.audit_loop())
        self._started=True
        LOG.info('silent_core started playcard=%s',play_state)
        return play_state

    async def shutdown(self):
        active=list(self.tasks)
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active,return_exceptions=True)
        self.tasks.clear()
        self._started=False


def install(app,service):
    current=getattr(service,'silent_core',None)
    if current is not None:
        return current
    core=SilentCore(app,service)
    # Publish the bridge before startup callbacks can schedule music.
    service.silent_core=core
    try:
        core.start()
    except BaseException:
        if getattr(service,'silent_core',None) is core:
            service.silent_core=None
        raise
    return core
