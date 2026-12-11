"""Normalize screen_sources to an asynchronous sequence without altering media.

Do not let awaitable/coroutine wrappers break screen.py's `async for` protocol.
No changes to codec, output dimensions, FPS, source quality or retries.
"""
from __future__ import annotations
import inspect

async def normalize_sources(source):
    """Yield original items from async iterators, awaitables, MediaBatch and sequences.

    Bounded nesting prevents malformed third-party wrappers from creating loops.
    Cancellation propagates. Async generator resources are closed when interrupted.
    """
    from .link_media import MediaBatch, MediaResult
    def valid(item):
        # ProgressiveMedia is not a MediaResult subclass in the original bot.
        # Keep the exact object so its session, streaming URL and close() survive.
        if isinstance(item, MediaResult):
            return True
        return (getattr(item, 'kind', None) in ('video','photo','animation')
                and hasattr(item, 'file') and hasattr(item, 'size')
                and hasattr(item, 'title'))
    for _ in range(8):
        if inspect.isawaitable(source):
            source=await source
            continue
        if source is None:return
        if isinstance(source,MediaBatch):
            for item in source.items:
                if not valid(item):
                    raise TypeError('screen source batch contains unsupported item')
                yield item
            return
        if valid(source):
            yield source
            return
        if hasattr(source,'__aiter__'):
            iterator=aiter(source)
            try:
                async for item in iterator:
                    if not valid(item):
                        raise TypeError('screen source yielded unsupported media type')
                    yield item
            finally:
                close=getattr(iterator,'aclose',None)
                if close is not None:
                    await close()
            return
        if isinstance(source,(list,tuple)):
            for item in source:
                if not valid(item):
                    raise TypeError('screen source list contains unsupported item')
                yield item
            return
        raise TypeError('screen source returned unsupported type: '+type(source).__name__)
    raise TypeError('screen source wrapper nesting limit exceeded')
