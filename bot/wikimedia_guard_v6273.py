"""Small, source-specific cooldown for repeated denied Wikimedia requests.

This is NOT a bypass for a 403. An identifying User-Agent can be supplied by
WIKIMEDIA_CONTACT=https://... or WIKIMEDIA_CONTACT=email@example.com.
"""
from __future__ import annotations
import asyncio
import logging
import os
import random
import re
import time
from urllib.parse import urlsplit

LOG=logging.getLogger('media_guard.wikimedia_guard')


def is_wikimedia_host(url):
    try:
        host=(urlsplit(str(url)).hostname or '').casefold()
        return (host.endswith('.wikipedia.org') or host.endswith('.wikiquote.org')) and urlsplit(str(url)).scheme=='https'
    except ValueError:
        return False


def contact_agent():
    contact=os.getenv('WIKIMEDIA_CONTACT','').strip()
    if len(contact)>200 or not contact or '\n' in contact or '\r' in contact:
        return None
    if not (re.fullmatch(r'https://[A-Za-z0-9._~:/?#@!$&\'()*+,;=%-]+',contact)
            or re.fullmatch(r'[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}',contact)):
        return None
    return 'MediaGuardBot/6.27.3 (' + contact + ')'


class WikimediaGuard:
    def __init__(self, original, clock=time.monotonic):
        self.original=original
        self.clock=clock
        self.deadlines={}
        self.failures={}
        self._locks={}

    async def __call__(self,url,**kwargs):
        if not is_wikimedia_host(url):
            return await self.original(url,**kwargs)
        from .web import SourceUnavailable
        host=urlsplit(url).hostname.casefold()
        now=self.clock()
        if self.deadlines.get(host,0)>now:
            raise SourceUnavailable('Wikimedia provider temporarily blocked; retry after cooldown')
        lock=self._locks.setdefault(host,asyncio.Lock())
        async with lock:
            if self.deadlines.get(host,0)>self.clock():
                raise SourceUnavailable('Wikimedia provider temporarily blocked; retry after cooldown')
            params=dict(kwargs)
            headers=dict(params.get('headers') or {})
            agent=contact_agent()
            if agent:
                headers['User-Agent']=agent
                params['headers']=headers
            try:
                data=await self.original(url,**params)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code=getattr(getattr(exc,'response',None),'status_code',None)
                if code in (403,429):
                    failures=self.failures.get(host,0)+1
                    self.failures[host]=failures
                    retry=getattr(getattr(exc,'response',None),'headers',{}).get('retry-after','')
                    delay=int(retry) if retry.isdecimal() else (min(86400, 3600 * (2 ** min(failures - 1, 5))) if code==403 else 120)
                    delay=max(60,min(86400,delay))
                    self.deadlines[host]=self.clock()+delay
                    LOG.warning('Wikimedia blocked | host=%s | status=%s | cooldown=%ds | attempts=%d',host,code,delay,failures)
                raise
            self.deadlines.pop(host,None)
            self.failures.pop(host,None)
            return data


def install(service):
    web=getattr(service,'web',None)
    if web is None or getattr(web,'_wikimedia_guard_v6273',None):
        return False
    wrapper=WikimediaGuard(web.json)
    web.json=wrapper
    web._wikimedia_guard_v6273=wrapper
    LOG.info('Wikimedia 403/429 cooldown enabled (no bypass; contact=%s)', 'configured' if contact_agent() else 'missing')
    return True
