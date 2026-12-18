"""/profile card: adapter onto bot.ui.renders.profile (see docs/DESIGN.md)."""
from __future__ import annotations
from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    username: str | None = None
    bio: str | None = None
    avatar: bytes | None = None


def render(profile: Profile) -> bytes:
    """JPEG bytes: avatar, name, @username and bio. Never a copy of Telegram's UI."""
    from ..ui.renders import profile as card
    return card(profile.name, profile.username, profile.bio, profile.avatar)
