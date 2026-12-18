"""/d top 3 of the day: adapter onto bot.ui.renders.podium (see docs/DESIGN.md)."""
import logging
import time

LOG = logging.getLogger('media_guard.rank44.d')


def render(rows, avatars, date_label, *, output='JPEG', return_layout=False, backdrop=None):
    from ..ui.renders import podium
    started = time.perf_counter()
    raw = podium(rows[:3], avatars or {}, date_label, backdrop=backdrop)
    LOG.info('D RENDER | elapsed_ms=%.1f bytes=%d', (time.perf_counter() - started) * 1000, len(raw))
    if return_layout:
        return raw, [{'rank': i + 1, 'user_id': int(r['user_id']), 'messages': int(r['messages'])}
                     for i, r in enumerate(rows[:3])]
    return raw
