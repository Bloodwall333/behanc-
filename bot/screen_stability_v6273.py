"""Screen-source async protocol bridge. No resolution/FPS/codecs modified.

Wrappers in older MediaGuard revisions were sometimes functions returning a
coroutine containing an async generator, or direct async generators. This
normalizer accepts both at every wrapping layer; never blindly await streams.
"""
from __future__ import annotations
import inspect
import logging
LOG = logging.getLogger('media_guard.screen_stability')


def _is_media(value):
    return (getattr(value, 'kind', None) in ('video', 'photo', 'animation')
            and hasattr(value, 'file') and hasattr(value, 'title'))


async def iter_items(source):
    """Yield media from async iterators, awaiting ONLY awaitables.

    Cleanup of an async iterator belongs to its direct caller. Chains of
    awaitables are bounded, cancellation is never swallowed, media bytes are
    not read or copied by this adapter.
    """
    seen = set()
    async def flatten(obj, depth):
        if depth > 10:
            raise TypeError('screen source awaitable nesting exceeded 10 levels')
        if inspect.isawaitable(obj):
            if id(obj) in seen:
                raise TypeError('screen source awaitable cycle')
            seen.add(id(obj))
            obj = await obj
            async for item in flatten(obj, depth + 1):
                yield item
        elif obj is None:
            return
        elif hasattr(obj, '__aiter__'):
            iterator = aiter(obj)
            try:
                async for raw in iterator:
                    async for item in flatten(raw, depth + 1):
                        yield item
            finally:
                close = getattr(iterator, 'aclose', None)
                if close is not None:
                    await close()
        elif _is_media(obj):
            yield obj
        elif isinstance(obj, (list, tuple)):
            if len(obj) > 200:
                raise TypeError('screen source batch exceeds 200 items')
            for entry in obj:
                async for item in flatten(entry, depth + 1):
                    yield item
        elif hasattr(obj, 'items') and isinstance(getattr(obj, 'items', None), (list, tuple)):
            async for item in flatten(obj.items, depth + 1):
                yield item
        else:
            raise TypeError('unsupported screen source: ' + type(obj).__name__)
    active = flatten(source, 0)
    try:
        async for value in active:
            yield value
    finally:
        await active.aclose()
