"""/w top 10 XP ranking: adapter onto bot.ui.renders (see docs/DESIGN.md)."""
import logging
import time

LOG = logging.getLogger('media_guard.rank44.w')


def render(rows, avatars, *, output='JPEG', return_layout=False, backdrop=None):
    if len(rows) > 10:
        raise ValueError('Ranking /w limited to top 10')
    from ..ui.renders import xp_top10
    started = time.perf_counter()
    raw = xp_top10(rows, avatars or {}, backdrop=backdrop)
    LOG.info('W RENDER | members=%d elapsed_ms=%.1f size=%d', len(rows), (time.perf_counter() - started) * 1000, len(raw))
    if return_layout:
        layout = [{'rank': i + 1, 'user_id': int(r['user_id']), 'level': int(r.get('level') or 0),
                   'xp': int(r.get('xp') or 0), 'xp_next': r.get('xp_next'), 'fill_ratio': r.get('fill_ratio')}
                  for i, r in enumerate(rows)]
        return raw, layout
    return raw
