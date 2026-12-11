"""Strictly clipped TOP-10 portraits and neutral, non-lettered placeholder.

Shares the v6.28.46 /w pixel geometry. Pure Pillow, no Telegram calls.
"""
from __future__ import annotations

import io
import warnings
from PIL import Image, ImageDraw, ImageOps, ImageFilter

MAX_BYTES=1_500_000
MAX_PIXELS=12_000_000


def _portrait(raw, side):
    if not isinstance(raw, (bytes, bytearray)) or not 40 < len(raw) <= MAX_BYTES:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as im:
                if im.format not in ('JPEG','PNG','WEBP') or im.width * im.height > MAX_PIXELS:
                    return None
                im.draft('RGB',(side,side))
                corrected=ImageOps.exif_transpose(im)
                result=ImageOps.fit(corrected.convert('RGB'),(side,side),Image.Resampling.LANCZOS,
                                    centering=(0.5, 0.42))
                return result
    except (OSError, ValueError, TypeError, Image.DecompressionBombError,
            Image.DecompressionBombWarning):
        return None


def _placeholder(size):
    """Anonymous profile icon; no initials, digits, fabricated photographs."""
    bg=Image.new('RGBA',(size,size),(16,24,36,255))
    d=ImageDraw.Draw(bg)
    for y in range(size):
        c=int(24+22*y/max(1,size-1))
        d.line((0,y,size,y),fill=(c//2,c,int(c*1.25),255))
    r=size/2
    d.ellipse((r-size*.16,size*.21,r+size*.16,size*.53),fill=(135,157,178,235))
    d.ellipse((size*.22,size*.61,size*.78,size*1.10),fill=(135,157,178,235))
    return bg


def photo(canvas, raw, name, box, *, bottom=None):
    """Drop-in v44.layers.photo compatible; tight, premultiplied AA circular mask."""
    x0,y0,x1,y1=map(int,box)
    size=x1-x0
    if size<=0 or y1-y0!=size or x0<0 or y0<0 or x1>canvas.width or y1>canvas.height:
        raise ValueError('TOP10 avatar box outside canvas')
    factor=4
    side=size*factor
    face=_portrait(raw,side)
    valid=face is not None
    if face is None:face=_placeholder(side)
    if face.mode!='RGBA':face=face.convert('RGBA')
    mask=Image.new('L',(side,side),0)
    d=ImageDraw.Draw(mask)
    # Inner inset preserves frame rim printed into the original artwork.
    pad=max(2,factor)
    d.ellipse((pad,pad,side-pad-1,side-pad-1),fill=255)
    face.putalpha(mask)
    face=face.resize((size,size),Image.Resampling.LANCZOS)
    if bottom is not None:
        cut=max(0,min(size,int(bottom-y0)))
        if cut<size:
            crop_mask=Image.new('L',(size,size),0)
            ImageDraw.Draw(crop_mask).rectangle((0,0,size,cut),fill=255)
            alpha=ImageOps.autocontrast(face.getchannel('A')) if False else face.getchannel('A')
            from PIL import ImageChops
            face.putalpha(ImageChops.multiply(alpha,crop_mask))
    canvas.paste(face,(x0,y0),face)
    return valid
