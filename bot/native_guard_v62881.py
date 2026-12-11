"""BEHANC 6.28.81 crash telemetry with suppression of duplicate alert storms.

Does not manipulate native ABI, restart budgets, worker sessions, or A/V quality.
"""
from collections import deque
import logging
import time

_HISTORY = deque(maxlen=128)
_LAST_ALERT = 0.0


def report_sigsegv(driver, logger=None):
    global _LAST_ALERT
    log = logger or logging.getLogger('media_guard.mg99_call')
    if getattr(driver, 'last_exit', None) != 139:
        return
    now = time.monotonic()
    _HISTORY.append(now)
    while _HISTORY and now - _HISTORY[0] > 600:
        _HISTORY.popleft()
    snapshot = getattr(driver, 'telemetry', {}) or {}
    resources = snapshot.get('resources', snapshot) if isinstance(snapshot, dict) else {}
    if not isinstance(resources, dict):
        resources = {}
    # Keep all events in logs; do not repeatedly emit a group ERROR for every
    # native process crash in a storm. No automatic retry or native call here.
    if now - _LAST_ALERT < 60:
        log.info('MG99 CALL | native_SIGSEGV | exit=139 | repeated=1 | ten_min_count=%d | alert_coalesced=1',len(_HISTORY))
        return
    _LAST_ALERT = now
    log.error('MG99 CALL | native_SIGSEGV | exit=139 | reason=%s | cpu_capacity=%s | ram_mb=%s | budget_s=%s | '
              'ten_min_count=%d | action=supervisor_recovery_only',
              getattr(driver, 'last_reason', ''), resources.get('cpu_percent_capacity'),resources.get('rss_mb'),
              int(getattr(getattr(driver, 'budget', None), 'wait', 0) or 0), len(_HISTORY))
