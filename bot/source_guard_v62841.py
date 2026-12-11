"""Scheduled source cooldown; manual requests remain available for recovery."""
import functools
import logging
import time

LOG=logging.getLogger('media_guard.sources41')


def state(owner):
    value=getattr(owner,'_mg41_sources',None)
    if value is None:
        value=owner._mg41_sources={}
    return value


def delay(owner,chat_id,kind):
    entry=state(owner).get((chat_id,kind))
    return max(0,entry[0]-time.monotonic()) if entry else 0


def guard(function):
    @functools.wraps(function)
    async def wrapped(self,chat_id,kind,*,scheduled=False,difficulty=None):
        key=(chat_id,kind)
        if scheduled and delay(self,*key)>0:
            return False
        try:
            result=await function(self,chat_id,kind,scheduled=scheduled,difficulty=difficulty)
        except Exception as exc:
            # Match the project's distinct SourceUnavailable classes, not every
            # ValueError or network/send failure. Never retry Telegram sends.
            if type(exc).__name__=='SourceUnavailable':
                old=state(self).get(key,(0,0))
                failures=min(4,old[1]+1)
                cooldown=min(14400,1800*2**(failures-1))
                state(self)[key]=(time.monotonic()+cooldown,failures)
                LOG.warning('MG41 source unavailable | kind=%s | cooldown_seconds=%d',kind,cooldown)
            raise
        if result:
            state(self).pop(key,None)
        return result
    return wrapped
