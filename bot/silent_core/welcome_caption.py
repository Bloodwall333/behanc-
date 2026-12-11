"""Remove only Telegram's *external* caption from welcome videos.

This adapter is installed solely within the verified welcome module, never on
Bot.send_video globally. No network calls, state, retries, or background tasks.
"""
from __future__ import annotations
from functools import wraps


def strip_video_caption(send):
    """Preserve all delivery options except visible caption and caption entities."""
    if not callable(send):
        raise TypeError('Expected Telegram send-video callable')

    @wraps(send)
    async def captionless(*args, **kwargs):
        kwargs.pop('caption', None)
        kwargs.pop('caption_entities', None)
        kwargs.pop('parse_mode', None)
        kwargs.pop('show_caption_above_media', None)
        return await send(*args, **kwargs)

    return captionless
