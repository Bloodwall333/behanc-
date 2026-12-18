"""/actv daily activity: adapter onto bot.ui.renders.activity (see docs/DESIGN.md)."""
from __future__ import annotations
import logging
import time
import unicodedata

LOG = logging.getLogger('media_guard.actv43')


def metrics(messages, goal=100):
    today = max(0, int(messages)); goal = max(1, int(goal))
    if today == 0:
        return 0.0, goal, 1, 0
    cycle = (today - 1) // goal + 1; within = (today - 1) % goal + 1
    return 100.0 * within / goal, goal - within, cycle, within


def clean(value, limit=180):
    text = unicodedata.normalize('NFC', str(value or ''))
    return ''.join(ch for ch in text if (ch in ('\u200d', '\ufe0f') or
                   unicodedata.category(ch) not in ('Cc', 'Cf', 'Cs'))).strip()[:limit]


def draw_scene(*, group_name, total_today, target_name, username=None, avatar=None,
               group_avatar=None, goal=100, requester_name='', requester_avatar=None, logo=None,
               output='JPEG', return_layout=False):
    """``logo`` (from /acover) replaces the group photo in the group chip."""
    from ..ui.renders import activity
    started = time.perf_counter()
    raw = activity(group_name, total_today, target_name, username, avatar, logo or group_avatar, goal)
    LOG.info('ACTV RENDER | elapsed_ms=%.1f bytes=%d', (time.perf_counter() - started) * 1000, len(raw))
    if return_layout:
        return raw, {}
    return raw
