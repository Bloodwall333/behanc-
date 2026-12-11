"""Low-overhead media stage timing; no changes to frame rate, codec or concurrency."""
from __future__ import annotations
import functools
import logging
import os
import time

LOG=logging.getLogger('media_guard.media_timing')


def instrument(service):
    """Expose slow-stage durations that distinguish search/upload/buffer delay.

    Does not retry or alter calls. Turning it off is possible with
    MEDIAGUARD_MEDIA_TIMING=0. Emits only slow stages, one line per operation.
    """
    if os.getenv('MEDIAGUARD_MEDIA_TIMING','1')=='0':return
    targets=((getattr(service,'screen',None),'start',7),
             (getattr(service,'music',None),'enqueue',5),
             (getattr(getattr(service,'music',None),'media',None),'lookup',6),
             (getattr(service,'links',None),'retrieve',10),
             (getattr(service,'screen_links',None),'screen_sources',8))
    for target,name,threshold in targets:
        if target is None:continue
        orig=getattr(target,name,None)
        if orig is None or not callable(orig) or not hasattr(orig,'__call__'):
            continue
        if getattr(orig,'_mg6265_instrumented',False):continue
        if name == 'screen_sources':
            # MG6275_SCREEN_STREAM_TIMING: preserve generator protocol, not coroutine.
            @functools.wraps(orig)
            async def watched_stream(*args,_orig=orig,_name=name,_threshold=threshold,**kwargs):
                import inspect
                wait_seconds = 0.0
                emitted = 0

                async def normalize(source, depth=0):
                    nonlocal wait_seconds
                    if depth > 12:
                        raise TypeError('screen source nesting limit exceeded')
                    if source is None:
                        return
                    # MediaResult / ProgressiveMedia must remain intact.
                    if (getattr(source, 'kind', None) in ('video','photo','animation')
                            and hasattr(source, 'file')):
                        yield source
                        return
                    if hasattr(source, '__aiter__'):
                        iterator = aiter(source)
                        try:
                            while True:
                                started = time.monotonic()
                                try:
                                    value = await anext(iterator)
                                except StopAsyncIteration:
                                    wait_seconds += time.monotonic() - started
                                    break
                                except BaseException:
                                    wait_seconds += time.monotonic() - started
                                    raise
                                wait_seconds += time.monotonic() - started
                                async for media in normalize(value, depth+1):
                                    yield media
                        finally:
                            closer = getattr(iterator, 'aclose', None)
                            if callable(closer):
                                await closer()
                        return
                    if inspect.isawaitable(source):
                        started = time.monotonic()
                        try:
                            result = await source
                        finally:
                            wait_seconds += time.monotonic() - started
                        async for media in normalize(result,depth+1):
                            yield media
                        return
                    if isinstance(source, (list,tuple)):
                        if len(source)>200:
                            raise TypeError('screen source list exceeded 200 items')
                        for item in source:
                            async for media in normalize(item,depth+1):
                                yield media
                        return
                    if isinstance(getattr(source,'items',None),(list,tuple)):
                        async for media in normalize(source.items,depth+1):
                            yield media
                        return
                    raise TypeError('invalid screen source type: '+type(source).__name__)

                stream = normalize(_orig(*args,**kwargs))
                try:
                    async for element in stream:
                        emitted += 1
                        yield element
                finally:
                    await stream.aclose()
                    if wait_seconds >= _threshold:
                        LOG.warning('MEDIA TIMING | stage=%s | source_wait=%.2fs | items=%d',
                                    _name,wait_seconds,emitted)
            watched_stream._mg6265_instrumented = True
            setattr(target,name,watched_stream)
            continue
        @functools.wraps(orig)
        async def watched(*args,_orig=orig,_name=name,_threshold=threshold,**kwargs):
            start=time.monotonic()
            try:
                return await _orig(*args,**kwargs)
            finally:
                elapsed=time.monotonic()-start
                if elapsed>=_threshold:
                    LOG.warning('MEDIA TIMING | stage=%s | elapsed=%.2fs',_name,elapsed)
        watched._mg6265_instrumented=True
        setattr(target,name,watched)
