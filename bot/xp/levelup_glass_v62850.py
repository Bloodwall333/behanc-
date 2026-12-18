"""Level-up notice: adapter onto bot.ui.renders.levelup (see docs/DESIGN.md)."""
from __future__ import annotations
import logging

LOG = logging.getLogger('media_guard.xp.levelup')


def generate_levelup_notice(profile, avatar=None, above=None, above_avatar=None,
                            below=None, below_avatar=None, background_cover=None):
    """JPEG bytes. ``background_cover`` (/xplevelbg) shows dimmed behind the card."""
    if int(profile['level']) < 0:
        raise ValueError('Level must be nonnegative')
    from ..ui.renders import levelup
    result = levelup(profile, avatar, above, above_avatar, below, below_avatar, background_cover)
    LOG.debug('levelup rendered: level=%s bytes=%d', int(profile['level']), len(result))
    return result
