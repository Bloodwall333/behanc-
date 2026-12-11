"""BEHANC 6.28.54: fail-closed detection of a delegated publisher's visual argument.

Do not infer support from **kwargs alone. Never execute the target as a probe,
and never retry an already-started call on TypeError (duplicate Telegram post).
"""
from __future__ import annotations
import inspect
import logging
import threading

LOG = logging.getLogger('media_guard.content_recovery_v62854')
_NOTICE_LOCK = threading.Lock()
_NOTICES = set()


def _chain(function):
    """Iterate decorated implementation signatures without running the callable."""
    seen = set()
    current = function
    for _ in range(32):
        key = id(current)
        if key in seen:
            return None
        seen.add(key)
        try:
            signature = inspect.signature(current, follow_wrapped=False)
        except (ValueError, TypeError):
            return None
        yield signature
        inner = getattr(current, '__wrapped__', None)
        if inner is None:
            return
        current = inner
    return None


def supports_visual(function):
    """Allow only when underlying implementation explicitly declares prefer_visual.

    Opaque **kwargs wrappers are transitively accepted only when the terminal
    implementation explicitly supports prefer_visual. A wrapper with no
    **kwargs and no named argument blocks the request.
    """
    signatures = list(_chain(function))
    if not signatures:
        return False
    actual_support = False
    for signature in signatures:
        parameters = signature.parameters
        has_named = ('prefer_visual' in parameters and
                     parameters['prefer_visual'].kind != inspect.Parameter.POSITIONAL_ONLY)
        has_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        if not (has_named or has_kwargs):
            return False
        if has_named:
            actual_support = True
    terminal = signatures[-1].parameters
    return actual_support and ('prefer_visual' in terminal and
            terminal['prefer_visual'].kind != inspect.Parameter.POSITIONAL_ONLY)


def visual_kwargs(function, prefer_visual):
    """Return safely supported keyword arguments, with bounded diagnostics.

    For a legacy publisher, the existing quiz difficulty is still forwarded.
    """
    if supports_visual(function):
        return {'prefer_visual': bool(prefer_visual)}
    if prefer_visual:
        source = getattr(function, '__qualname__', type(function).__name__)
        notice = (getattr(function, '__module__', ''), source)
        with _NOTICE_LOCK:
            if notice not in _NOTICES and len(_NOTICES) < 64:
                _NOTICES.add(notice)
                LOG.warning('Visual preference unsupported by legacy publisher; preserving quiz difficulty; publisher=%s', source)
    return {}
