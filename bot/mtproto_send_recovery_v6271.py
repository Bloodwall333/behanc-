"""Bounded resilience for large-media MTProto uploads.

Only retries an exception *proved* to arise in Pyrogram save_file, before
send_media RPC. Network errors after a send are NOT retried to avoid duplicate posts.
"""
from __future__ import annotations
import asyncio
import logging
import os
import traceback

LOG = logging.getLogger('media_guard.mtproto_upload_recovery')
UPLOAD_GATE = asyncio.Lock()


def upload_stage_timed_out(exc):
    # Avoid matching generic TimeoutError from send_video, which may have
    # already published a Telegram message.
    if not isinstance(exc, (TimeoutError, asyncio.TimeoutError)) and 'request timed out' not in str(exc).casefold():
        return False
    tb = exc.__traceback__
    while tb is not None:
        filename = tb.tb_frame.f_code.co_filename.replace('\\','/').lower()
        if filename.endswith('/pyrogram/methods/advanced/save_file.py'):
            return True
        tb = tb.tb_next
    return False


class ResilientMTProtoSender:
    """Serializes upload sessions; one re-auth only for proven pre-send failures."""
    def __init__(self, sender_factory):
        self.factory=sender_factory
        self.sender=None
        self._locked=False

    async def __aenter__(self):
        await UPLOAD_GATE.acquire()
        self._locked=True
        try:
            self.sender=await self.factory().__aenter__()
        except BaseException:
            self._locked=False
            UPLOAD_GATE.release()
            raise
        return self

    async def __aexit__(self, typ, value, tb):
        try:
            if self.sender is not None:
                await self.sender.__aexit__(typ,value,tb)
        finally:
            self.sender=None
            if self._locked:
                self._locked=False
                UPLOAD_GATE.release()

    async def send(self, **kwargs):
        # Default one retry. Set to 0 to disable additional attempts.
        enabled=os.getenv('MEDIAGUARD_UPLOAD_RECOVERY_RETRY','1').strip()!='0'
        try:
            return await self.sender.send(**kwargs)
        except Exception as exc:
            if not enabled or not upload_stage_timed_out(exc):
                raise
            LOG.warning('Large upload timed out before media send; restarting isolated sender once')
            # Do not reuse potentially unhealthy media sessions.
            try:
                await self.sender.__aexit__(type(exc),exc,exc.__traceback__)
            finally:
                self.sender=None
            await asyncio.sleep(1.5)
            self.sender=await self.factory().__aenter__()
            return await self.sender.send(**kwargs)
