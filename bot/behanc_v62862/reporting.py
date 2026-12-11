"""Capture broad silent command catches, including failures before final startup."""
from __future__ import annotations

import asyncio
from collections import deque
import sys
import traceback

_sink = None
_pending = deque(maxlen=128)


def bind(index):
    global _sink
    _sink = index
    while _pending:
        area, detail = _pending.popleft()
        index.capture(area, detail)


def unbind(index):
    global _sink
    if _sink is index:
        _sink = None


def swallowed(area):
    """Called inside an existing except block; it does not alter its fallback."""
    try:
        kind, error, tb = sys.exc_info()
        if error is None or isinstance(error, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            return
        area = 'suppressed.' + str(area)
        if _sink is not None:
            _sink.capture(area, error)
        else:
            # Keep bounded text, not traceback objects or their local variables.
            detail = ''.join(traceback.format_exception(kind, error, tb))[:2000]
            _pending.append((area, detail))
    except Exception:
        # The fallback already belongs to the old module; capture must not
        # replace it with a second exception during interpreter shutdown.
        return
