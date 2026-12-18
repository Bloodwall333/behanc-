"""/msg messages today: adapter onto bot.ui.renders.daily_messages (see docs/DESIGN.md)."""
from __future__ import annotations
from .stats import DailySnapshot


def render_card(group_name: str, snapshot: DailySnapshot, photo: bytes | None = None) -> bytes:
    from ..ui.renders import daily_messages
    return daily_messages(group_name, snapshot.observed, snapshot.end_local, snapshot.coverage_note, photo)
