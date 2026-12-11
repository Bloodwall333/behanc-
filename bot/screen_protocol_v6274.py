"""v6.27.4: single screen media protocol adapter. No video transcoding changes."""
from __future__ import annotations
import inspect
import logging
import time

LOG=logging.getLogger('media_guard.screen_protocol')

def _media(item):
    return getattr(item,'kind',None) in ('video','photo','animation') and hasattr(item,'file') and hasattr(item,'title')

async def iter_screen_sources(source):
    """Consume layered extractors safely and close active async generators on cancellation.

    Await only real awaitables; never await an async generator. This also handles
    awaitables returned by legacy wrappers, batches, and progressive media.
    No I/O except the original extractor's own operations is performed here.
    """
    nesting=set()
    opened=[]
    begun=time.monotonic()
    emitted=0
    async def walk(obj,depth):
        if depth > 12:raise TypeError('screen_source_nesting_limit')
        if obj is None:return
        if _media(obj):
            yield obj
            return
        if hasattr(obj,'__aiter__'):
            iterator=aiter(obj)
            opened.append(iterator)
            try:
                async for item in iterator:
                    async for movie in walk(item,depth+1):yield movie
            finally:
                opened.pop()
                closer=getattr(iterator,'aclose',None)
                if closer is not None:await closer()
            return
        if inspect.isawaitable(obj):
            ident=id(obj)
            if ident in nesting:raise TypeError('screen_source_awaitable_cycle')
            nesting.add(ident)
            try:
                result=await obj
                async for movie in walk(result,depth+1):yield movie
            finally:nesting.remove(ident)
            return
        if isinstance(obj,(tuple,list)):
            if len(obj)>200:raise TypeError('screen_source_batch_overflow')
            for item in obj:
                async for movie in walk(item,depth+1):yield movie
            return
        items=getattr(obj,'items',None)
        if isinstance(items,(list,tuple)):
            async for movie in walk(items,depth+1):yield movie
            return
        raise TypeError('screen_source_invalid_type_'+type(obj).__name__)
    generator=walk(source,0)
    try:
        async for media in generator:
            emitted+=1
            yield media
    finally:
        await generator.aclose()
        LOG.debug('SCREEN SOURCE | delivered=%d | seconds=%.2f',emitted,time.monotonic()-begun)
