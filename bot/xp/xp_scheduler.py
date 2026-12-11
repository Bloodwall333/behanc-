"""Low-priority outbox supervisor with bounded concurrency."""
import asyncio
import logging
from .levelup_runtime_v6279 import notify_level_up  # MG_XP_LEVELUP_COMPAT_6279

LOG=logging.getLogger('media_guard.xp.scheduler')

class XPScheduler:
    def __init__(self,controller):
        self.controller=controller
        self.task=None

    async def start(self):
        if not self.task or self.task.done():
            self.task=asyncio.create_task(self.run(),name='xp_notification_worker')

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
            self.task=None

    async def run(self):
                from ..runtime_xp_v628424 import run_outbox  # BE424_RUNTIME_XP
                await run_outbox(self)
