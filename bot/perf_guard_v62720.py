"""Bounded performance/reliability helpers for Media Guard 6.27.20.

No background tasks, network I/O, Telegram API mutation, media re-encoding,
resolution/FPS changes, or permission changes. Works with older spool engines.
"""
from __future__ import annotations

import logging
import os
import time

LOG = logging.getLogger('media_guard.perf_guard_v62720')


def bounded_env(name: str, default: int, minimum: int, maximum: int) -> int:
    """Reject invalid values, including nonnumbers, instead of breaking startup."""
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError, OverflowError):
        return default
    return min(maximum, max(minimum, value))


def repair_spool_fields(cls):
    """Supply truthful *unknown* defaults for optional spool status attributes.

    Some incremental releases used status properties before all worker versions
    implemented them. Class defaults do not override values assigned by the
    concrete spool instance. A zero speed means 'unmeasured', not fake progress.
    This operation is idempotent; no changes to the download implementation.
    """
    if not isinstance(cls, type) or cls.__name__ != 'ScreenSpoolSession':
        return False
    fixed = []
    for name, default in (('download_bps', 0.0), ('announced_total', 0)):
        if not hasattr(cls, name):
            try:
                setattr(cls, name, default)
                fixed.append(name)
            except (TypeError, AttributeError):
                LOG.warning('SPOOL COMPAT | cannot set field %s', name)
    if fixed:
        LOG.warning('SPOOL COMPAT | missing metrics initialized: %s', ', '.join(fixed))
    return bool(fixed)


class SlowCallMeter:
    """Bounded in-memory timing histogram; never logs usernames or URLs."""
    __slots__ = ('counts', 'slow', 'last_log', 'warn_after_s')

    def __init__(self, warn_after_s=2.5):
        self.counts = [0, 0, 0, 0, 0]
        self.slow = 0
        self.last_log = 0.0
        self.warn_after_s = max(0.5, min(30, float(warn_after_s)))

    def observe(self, duration_s, label='handler'):
        if duration_s < 0:
            return
        idx = next((i for i, bound in enumerate((0.1, 0.5, 1.5, 5.0)) if duration_s <= bound), 4)
        self.counts[idx] += 1
        if duration_s >= self.warn_after_s:
            self.slow += 1
            now = time.monotonic()
            if now - self.last_log >= 45:
                self.last_log = now
                LOG.warning('SLOW HANDLER | kind=%s | latency_ms=%d | bucket_counts=%s',
                            str(label)[:32], round(duration_s * 1000), self.counts)


_handler_meter = SlowCallMeter()


def record_handler_latency(elapsed, name):
    _handler_meter.observe(elapsed, name)
