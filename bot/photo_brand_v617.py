"""Backward-compatible image signature hook (music still calls it). No drawing."""
from __future__ import annotations


def branded_photo(data: bytes, logo: bytes) -> bytes:
    """Pass-through: images are never watermarked."""
    return data
