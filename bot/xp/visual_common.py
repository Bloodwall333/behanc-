"""Shared image primitives for clean, data-driven XP cards. No fonts bundled."""
from __future__ import annotations
from pathlib import Path
from functools import lru_cache
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont, ImageOps

FONT_REGULAR = [
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf',
    '/system/fonts/NotoSans-Regular.ttf',
]
FONT_BOLD = [
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf',
    '/system/fonts/NotoSans-Bold.ttf',
]


@lru_cache(maxsize=64)
def font(size: int, bold: bool = False):
    for file in FONT_BOLD if bold else FONT_REGULAR:
        if Path(file).is_file():
            return ImageFont.truetype(file, size=int(size))
    return ImageFont.load_default(size=int(size))


def fit(draw: ImageDraw.ImageDraw, text, max_width: int, size=36, minimum=18, bold=False):
    text = ' '.join(str(text or '').replace('\x00', '').split()) or 'participante'
    for pt in range(size, minimum - 1, - 1):
        face = font(pt, bold)
        if draw.textbbox((0, 0), text, font=face)[2] <= max_width:
            return text, face
    face = font(minimum, bold)
    while len(text) > 1 and draw.textbbox((0, 0), text + '…', font=face)[2] > max_width:
        text = text[:-1]
    return text + '…', face


def gradient(size, top=(8, 14, 25), bottom=(16, 29, 47)):
    w, h = size
    image = Image.new('RGB', (w, h))
    d = ImageDraw.Draw(image)
    for y in range(h):
        f = y / max(1, h - 1)
        d.line((0, y, w, y), fill=tuple(int(a * (1-f) + b * f) for a, b in zip(top, bottom)))
    return image


def radius_crop(image: Image.Image, size: tuple[int, int], radius=22, center=(.5, .5)):
    pic = ImageOps.fit(image.convert('RGB'), size, Image.Resampling.LANCZOS, centering=center)
    mask = Image.new('L', size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0], size[1]), radius=radius, fill=255)
    return pic, mask


def portrait(image: Image.Image, data: bytes | None, rect, radius=20):
    x0, y0, x1, y1 = map(int, rect)
    size = (x1-x0, y1-y0)
    raw = None
    if data:
        try:
            with Image.open(BytesIO(data)) as pic:
                if pic.width * pic.height <= 18_000_000:
                    raw = ImageOps.exif_transpose(pic).convert('RGB')
        except (OSError, ValueError):
            raw = None
    if raw is None:
        raw = gradient(size, top=(26, 52, 88), bottom=(16, 34, 61))
        d = ImageDraw.Draw(raw)
        cx, cy = size[0]//2, size[1]//2
        s = min(size)
        d.ellipse((cx-s*.20, cy-s*.29, cx+s*.20, cy+s*.10), fill=(104, 132, 164))
        d.rounded_rectangle((cx-s*.35, cy+s*.12, cx+s*.35, cy+s*.64), radius=int(s*.2), fill=(104, 132, 164))
    cropped, mask = radius_crop(raw, size, radius, center=(.5, .39))
    image.paste(cropped, (x0, y0), mask)


def cover_hero(image: Image.Image, cover: bytes | None, rect, radius=30):
    if not cover:
        return False
    try:
        with Image.open(BytesIO(cover)) as im:
            if im.width * im.height > 18_000_000:
                return False
            pic, mask = radius_crop(ImageOps.exif_transpose(im), (rect[2]-rect[0], rect[3]-rect[1]), radius)
    except (OSError, ValueError):
        return False
    image.paste(pic, (rect[0], rect[1]), mask)
    # A transparent navy tint keeps white title readable while preserving the original banner.
    overlay = Image.new('RGBA', pic.size, (3, 13, 30, 125))
    tint = Image.alpha_composite(pic.convert('RGBA'), overlay).convert('RGB')
    image.paste(tint, (rect[0], rect[1]), mask)
    return True


def jpeg_bytes(image: Image.Image, quality=90) -> bytes:
    out = BytesIO()
    image.save(out, 'JPEG', quality=quality, optimize=True, subsampling=0)
    return out.getvalue()
