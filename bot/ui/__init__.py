"""Behanc render kit: one visual language for every image the bot sends.

``kit`` holds tokens and drawing primitives, ``cards`` the finished cards.
Every card is a pure function that returns encoded image bytes.
"""

from . import kit
from .cards import info, leaderboard, now_playing, profile, rank_timeline, warm

__all__ = ["kit", "rank_timeline", "leaderboard", "profile", "now_playing", "info", "warm"]
