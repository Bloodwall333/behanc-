"""/gc group message total: adapter onto bot.ui.renders (see docs/DESIGN.md)."""
from __future__ import annotations


def render_gc(group_name, total, first_at, top, group_photo=None, member_photos=()):
    """JPEG bytes: group identity, all-time total, top chatters on the rail."""
    from ..ui.renders import group_messages
    return group_messages(group_name, total, first_at, top, group_photo, member_photos)
