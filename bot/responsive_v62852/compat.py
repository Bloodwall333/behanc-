"""Adapt an optional visual preference BEFORE one publication invocation."""
import inspect


async def publish_compatible(function, *args, **kwargs):
    signature = inspect.signature(function)
    accepts_extra = any(p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in signature.parameters.values())
    if 'prefer_visual' not in signature.parameters and not accepts_extra:
        kwargs.pop('prefer_visual', None)
    # Other unsupported parameters, including explicit difficulty and scheduled,
    # remain errors; there is no fallback invocation after an internal TypeError.
    signature.bind(*args, **kwargs)
    result = function(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result

