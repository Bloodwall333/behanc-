"""BEHANC /str conversion and conservative command admission, v6.29.01.

All conversion work runs locally through FFmpeg; only Telegram Bot API used to
fetch and deliver a media message. No additional external services.
"""
from .core import install
