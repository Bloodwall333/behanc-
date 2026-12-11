"""Read-only MTProto inspection. Never reconnects/interrupts live calls."""
from __future__ import annotations
import asyncio
import logging
import time

LOG=logging.getLogger('behanc.silent_core.mtproto')


class MTProtoGuard:
    def __init__(self,service):
        self.service=service
        self.last_snapshot={}
        self._flood_wait_until=0.0

    def inspect_mtproto_sessions(self)->dict:
        voice=getattr(self.service,'voice',None)
        cfg=getattr(voice,'cfg',None)
        driver=getattr(voice,'driver',None)
        return {'ready':bool(getattr(cfg,'ready',False)),
                'connected':bool(getattr(voice,'connected',False)),
                'driver_connected':bool(getattr(driver,'connected',False)) if driver else False,
                'call_active':bool(getattr(voice,'connected',False)),
                'reconnect_policy':'existing_voice_supervisor_only'}

    def validate_session_ownership(self)->bool:
        return self.inspect_mtproto_sessions()['ready']

    def protect_voice_session(self)->bool:
        return self.inspect_mtproto_sessions()['call_active']

    def monitor_flood_wait(self,seconds:float|int|None):
        if seconds and seconds>0:
            self._flood_wait_until=max(self._flood_wait_until,time.monotonic()+float(seconds))

    def inspect_rpc_failures(self,exc:Exception)->dict:
        return {'type':type(exc).__name__,
                'family':'flood_wait' if 'flood' in type(exc).__name__.lower()
                          else 'timeout' if 'timeout' in type(exc).__name__.lower()
                          else 'generic'}

    async def reconnect_transport_safely(self)->bool:
        # Never invoke an undocumented reconnect() method of a live MTProto
        # controller. That is exclusively the responsibility of voice supervisor.
        return False

    async def tick(self)->dict:
        snap=self.inspect_mtproto_sessions()
        snap['flood_wait_remaining']=max(0,round(self._flood_wait_until-time.monotonic()))
        self.last_snapshot=snap
        return snap

    async def run(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning('MTProto audit failed type=%s',type(exc).__name__)
            await asyncio.sleep(90)
