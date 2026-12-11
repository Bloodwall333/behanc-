"""Scoped image signature. Only philosophy cards receive the bot watermark.

All other legacy callers retain compatibility with ``branded_photo`` but
never receive a watermark: no black badges in /im, /w, /ship, level ups,
profile pictures, music artwork, downloads, or research media.
"""
from __future__ import annotations

import io
import logging
from PIL import Image, ImageOps

LOG = logging.getLogger('media_guard.photo.brand')


def branded_photo(data: bytes, logo: bytes) -> bytes:
    """Backward-compatible pass-through. Deliberately no visual modification."""
    return data


def _matte_black_background(icon: Image.Image) -> Image.Image:
    """Make a black-background logo transparent, preserving colored glyphs.

    Distant black regions are removed with a soft luminance ramp to avoid
    dark JPEG fringes. Real alpha channels are respected first. This only
    processes the configured branding image, never user photos.
    """
    icon = icon.convert('RGBA')
    pix = icon.load()
    for yy in range(icon.height):
        for xx in range(icon.width):
            r,g,b,a = pix[xx,yy]
            # Only remove near-black neutral pixels; saturated purple survives.
            mx,mn = max(r,g,b), min(r,g,b)
            if mx < 26:
                opacity = 0
            elif mx < 77 and mx-mn < 23:
                opacity = int(a * (mx-26)/51)
            else:
                opacity = a
            if opacity != a:
                pix[xx,yy] = (r,g,b,max(0,min(255,opacity)))
    return icon


def philosophy_photo(data: bytes, logo: bytes) -> bytes:
    """Small, borderless, transparent logo only on philosophy images.

    Retains quote typography and philosopher portrait, keeps all other pixels
    unchanged outside the logo area, and bounds image decoding resources.
    """
    if not data or not logo or len(data)>12_000_000 or len(logo)>1_800_000:
        return data
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.width*source.height > 20_000_000 or min(source.size)<400:
                return data
            canvas = ImageOps.exif_transpose(source).convert('RGB')
        with Image.open(io.BytesIO(logo)) as source_logo:
            if source_logo.width*source_logo.height>6_000_000:
                return data
            icon = ImageOps.exif_transpose(source_logo).convert('RGBA')
        icon.thumbnail((64,64), Image.Resampling.LANCZOS)
        icon = _matte_black_background(icon)
        x = canvas.width - icon.width - 38
        y = 36
        rgba = canvas.convert('RGBA')
        rgba.alpha_composite(icon, (x,y))
        buf = io.BytesIO()
        rgba.convert('RGB').save(buf, format='JPEG', quality=93, optimize=True, subsampling=0)
        return buf.getvalue()
    except (OSError, ValueError, TypeError, Image.DecompressionBombError) as exc:
        LOG.warning('Quote signature omitted: %s',type(exc).__name__)
        return data
