"""/im member card: adapter onto bot.ui.renders.member_rank (see docs/DESIGN.md)."""
from __future__ import annotations


def render_im(name, username, stats, progress, portrait=None, neighbors=(None, None), neighbor_photos=(None, None)):
    from ..ui.renders import member_rank
    return member_rank(name, username, stats, progress, portrait, neighbors, neighbor_photos)
