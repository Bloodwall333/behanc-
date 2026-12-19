"""Behanc render kit (Pillow only).

Tokens come from docs/DESIGN.md. Everything heavy (background, shape masks,
glows, gradients) is cached by size, so a card render is mostly cheap pastes
plus text. Shapes are antialiased by drawing their masks at 4x once and
downscaling; text is antialiased by FreeType. No per-pixel Python loops.
"""

from __future__ import annotations

import io
import os
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Sequence

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

# --------------------------------------------------------------------- tokens


def _hex(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


BG = _hex("#120709")
BG_GLOW = _hex("#4a0e18")
SURFACE = _hex("#1f0e12")
SURFACE_HI_TOP = _hex("#3b1d23")
SURFACE_HI_BOTTOM = _hex("#2a1216")
STROKE = _hex("#3a1a20")
STROKE_HI = _hex("#e0566d")
ACCENT = _hex("#e8365a")
GLOW_OPACITY = 0.35
GLOW_BLUR = 28
RAIL = _hex("#6a1524")
TEXT = _hex("#f6eef0")
TEXT_2 = _hex("#a8959a")
TEXT_3 = _hex("#7d6c70")

# Derived shades used to match the reference image (kept here, not in cards).
BG_GLOW_HOT = (96, 19, 34)        # bottom corners are a touch hotter than bg_glow
SURFACE_REST = (32, 15, 19)       # resting pill fill as it reads over the bg
STROKE_REST = (64, 32, 39)        # resting outline as it reads in the reference
FOCUS_TOP = (84, 50, 58)          # focus pill sheen (top) -> SURFACE_HI_BOTTOM
FOCUS_BASE = (13, 3, 5)           # the dark slab under the lifted focus pill
NUMBER = (184, 178, 180)          # resting rank numbers (neutral light grey)
RING = (190, 186, 188)            # resting timeline dot ring
CONNECTOR = (104, 100, 102)       # resting dot -> pill connector

WIDTH = 1200
MARGIN = 48
GRID = 8
SS = 4  # supersampling factor for shape masks

LABEL_TRACKING = 0.2  # em, for small caps-like labels

# ---------------------------------------------------------------------- fonts

_WEIGHTS = {
    "regular": "Inter-Regular.otf",
    "medium": "Inter-Medium.otf",
    "semibold": "Inter-SemiBold.otf",
    "bold": "Inter-Bold.otf",
}


def font_dir() -> Path:
    env = os.environ.get("BEHANC_FONT_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "assets" / "fonts"


@lru_cache(maxsize=64)
def font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(font_dir() / _WEIGHTS[weight]), int(size))


# ----------------------------------------------------------------- text tools


_MEASURE = ImageDraw.Draw(Image.new("L", (1, 1)))


def _length(text: str, fnt: ImageFont.FreeTypeFont) -> float:
    # Through ImageDraw so bot.glyphs (emoji / CJK / Arabic fallback) is honoured.
    return _MEASURE.textlength(text, font=fnt)


def text_width(text: str, fnt: ImageFont.FreeTypeFont, tracking: float = 0.0) -> float:
    if not text:
        return 0.0
    if not tracking:
        return _length(text, fnt)
    return sum(fnt.getlength(ch) for ch in text) + tracking * (len(text) - 1)


def fit(text: str, fnt: ImageFont.FreeTypeFont, max_w: float, tracking: float = 0.0) -> str:
    """Return ``text`` or its longest prefix + '…' that fits ``max_w``."""
    text = " ".join(str(text or "").split())
    if text_width(text, fnt, tracking) <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if text_width(text[:mid].rstrip() + "…", fnt, tracking) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return (text[:lo].rstrip() + "…") if lo else "…"


def fit_size(text: str, weight: str, size: int, min_size: int, max_w: float) -> ImageFont.FreeTypeFont:
    """Shrink a font step by step (down to ``min_size``) until ``text`` fits."""
    s = size
    while s > min_size and _length(text, font(weight, s)) > max_w:
        s -= 2
    return font(weight, s)


def wrap(text: str, fnt: ImageFont.FreeTypeFont, max_w: float, max_lines: int = 3) -> list[str]:
    words = " ".join(str(text or "").split()).split(" ")
    lines: list[str] = []
    cur = ""
    for word in words:
        trial = f"{cur} {word}".strip()
        if _length(trial, fnt) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1 :])]
    return [fit(line, fnt, max_w) for line in lines]


def draw_text(
    img: Image.Image,
    xy: tuple[float, float],
    text: str,
    fnt: ImageFont.FreeTypeFont,
    fill,
    anchor: str = "ls",
    tracking: float = 0.0,
) -> float:
    """Draw text (optionally letter-spaced). ``anchor`` like Pillow: l/m/r + s/m.

    Returns the drawn width.
    """
    draw = ImageDraw.Draw(img)
    if not tracking:
        draw.text(xy, text, font=fnt, fill=fill, anchor=anchor)
        return _length(text, fnt)
    width = text_width(text, fnt, tracking)
    x, y = xy
    h = anchor[0]
    if h == "r":
        x -= width
    elif h == "m":
        x -= width / 2
    v = "l" + anchor[1]
    for ch in text:
        draw.text((x, y), ch, font=fnt, fill=fill, anchor=v)
        x += fnt.getlength(ch) + tracking
    return width


def label(img, xy, text, size=16, fill=TEXT_3, anchor="ls", weight="semibold") -> float:
    """Small letter-spaced uppercase label (``RANK``, ``NOW PLAYING``)."""
    fnt = font(weight, size)
    return draw_text(img, xy, text.upper(), fnt, fill, anchor=anchor, tracking=size * LABEL_TRACKING)


def text_glow(img, xy, text, fnt, color=ACCENT, opacity=0.55, blur=10, anchor="ls", tracking=0.0):
    """Soft colored halo behind a piece of text (draw the text itself after)."""
    width = int(text_width(text, fnt, tracking)) + 1
    asc, desc = fnt.getmetrics()
    pad = blur * 3
    w, h = width + 2 * pad, asc + desc + 2 * pad
    m = Image.new("L", (w, h), 0)
    x0 = pad
    draw_text(m, (x0, pad + asc), text, fnt, 255, anchor="ls", tracking=tracking)
    q = 2
    small = m.resize((max(1, w // q), max(1, h // q)), Image.BILINEAR).filter(ImageFilter.GaussianBlur(blur / q))
    mask = small.resize((w, h), Image.BILINEAR).point(_alpha_lut(opacity))
    x, y = xy
    if anchor[0] == "r":
        x -= width
    elif anchor[0] == "m":
        x -= width / 2
    if anchor[1] == "s":
        y -= asc
    elif anchor[1] == "m":
        y -= (asc + desc) / 2
    img.paste(color, (int(round(x - pad)), int(round(y - pad))), mask)


# ------------------------------------------------------------------ utilities


@lru_cache(maxsize=64)
def _alpha_lut(opacity: float) -> list[int]:
    return [int(v * opacity + 0.5) for v in range(256)]


def scale_mask(mask: Image.Image, opacity: float) -> Image.Image:
    return mask if opacity >= 1 else mask.point(_alpha_lut(round(opacity, 3)))


def mix(a, b, t: float) -> tuple[int, int, int]:
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))  # type: ignore[return-value]


# ------------------------------------------------------------------ gradients


@lru_cache(maxsize=64)
def vgradient(w: int, h: int, stops: tuple) -> Image.Image:
    """Vertical RGB gradient. ``stops`` = ((pos 0..1, (r,g,b)), ...)."""
    col = []
    for y in range(h):
        t = y / max(1, h - 1)
        for i in range(len(stops) - 1):
            p0, c0 = stops[i]
            p1, c1 = stops[i + 1]
            if t <= p1 or i == len(stops) - 2:
                u = 0.0 if p1 == p0 else min(1.0, max(0.0, (t - p0) / (p1 - p0)))
                col.append(mix(c0, c1, u))
                break
    strip = Image.new("RGB", (1, h))
    strip.putdata(col)
    return strip.resize((w, h), Image.NEAREST)


@lru_cache(maxsize=32)
def _corner_blob(rx: int, ry: int, gamma: float) -> Image.Image:
    base = Image.radial_gradient("L")  # 256x256, value ~ 1.41 * distance from centre
    lut = [int(255 * max(0.0, 1 - v / 180) ** gamma) for v in range(256)]
    return base.point(lut).resize((2 * rx, 2 * ry), Image.BILINEAR)


@lru_cache(maxsize=1)
def _grain_tile() -> Image.Image:
    noise = Image.effect_noise((256, 256), 18).point(lambda v: max(0, min(255, round((v - 128) / 12) + 128)))
    return Image.merge("RGB", (noise, noise, noise))


@lru_cache(maxsize=24)
def background(w: int, h: int) -> Image.Image:
    """Dark wine canvas with red light bleeding from the four corners.

    The light is smooth, so it is composed at quarter size and upscaled once.
    """
    q = 4
    sw, sh = max(1, w // q), max(1, h // q)
    rx = max(1, int(w * 0.42) // q)
    ry = max(1, int(min(h * 0.36, 380)) // q)
    mask = Image.new("L", (sw, sh), 0)
    for cx, cy, strength in ((0, 0, 0.68), (sw, 0, 0.68), (0, sh, 1.0), (sw, sh, 1.0)):
        layer = Image.new("L", (sw, sh), 0)
        layer.paste(scale_mask(_corner_blob(rx, ry, 1.6), strength), (cx - rx, cy - ry))
        mask = ImageChops.lighter(mask, layer)
    small = Image.new("RGB", (sw, sh), BG)
    small.paste(BG_GLOW_HOT, (0, 0), mask)
    img = small.resize((w, h), Image.BICUBIC)
    # faint grain so the gradients never band after JPEG
    grain = Image.new("RGB", (w, h))
    tile = _grain_tile()
    for ty in range(0, h, tile.height):
        for tx in range(0, w, tile.width):
            grain.paste(tile, (tx, ty))
    return ImageChops.add(img, grain, scale=1.0, offset=-128)


def canvas(h: int, w: int = WIDTH) -> Image.Image:
    return background(w, int(h)).copy()


# --------------------------------------------------------------------- shapes


@lru_cache(maxsize=128)
def round_mask(w: int, h: int, r: float | None = None, stroke: float = 0.0) -> Image.Image:
    """Antialiased rounded-rect mask (filled, or only an outline of ``stroke`` px)."""
    r = h / 2 if r is None else min(r, h / 2, w / 2)
    big = Image.new("L", (w * SS, h * SS), 0)
    d = ImageDraw.Draw(big)
    d.rounded_rectangle((0, 0, w * SS - 1, h * SS - 1), radius=r * SS, fill=255)
    if stroke:
        s = stroke * SS
        d.rounded_rectangle((s, s, w * SS - 1 - s, h * SS - 1 - s), radius=max(0, r * SS - s), fill=0)
    return big.resize((w, h), Image.BOX)


@lru_cache(maxsize=64)
def circle_mask(d: int, stroke: float = 0.0) -> Image.Image:
    return round_mask(d, d, d / 2, stroke)


def pill(
    img: Image.Image,
    box: Sequence[int],
    fill=SURFACE_REST,
    stroke=STROKE_REST,
    stroke_w: float = 1.5,
    radius: float | None = None,
    gradient: tuple | None = None,
    stroke_gradient: tuple | None = None,
    opacity: float = 1.0,
) -> None:
    """Rounded rectangle. ``gradient``/``stroke_gradient`` = vertical stops."""
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    w, h = x1 - x0, y1 - y0
    mask = scale_mask(round_mask(w, h, radius), opacity)
    src = vgradient(w, h, gradient) if gradient else fill
    img.paste(src, (x0, y0), mask)
    if stroke_w and (stroke or stroke_gradient):
        smask = scale_mask(round_mask(w, h, radius, stroke_w), opacity)
        ssrc = vgradient(w, h, stroke_gradient) if stroke_gradient else stroke
        img.paste(ssrc, (x0, y0), smask)


@lru_cache(maxsize=32)
def _glow_mask(w: int, h: int, r: float | None, blur: float, opacity: float, spread: int) -> Image.Image:
    q = 4
    pad = int(blur * 2.5) + spread
    W, H = w + 2 * pad, h + 2 * pad
    small = Image.new("L", (max(1, W // q), max(1, H // q)), 0)
    rr = (h / 2 if r is None else r) + spread
    ImageDraw.Draw(small).rounded_rectangle(
        ((pad - spread) / q, (pad - spread) / q, (pad + w + spread) / q, (pad + h + spread) / q),
        radius=rr / q,
        fill=255,
    )
    small = small.filter(ImageFilter.GaussianBlur(blur / q))
    return small.resize((W, H), Image.BILINEAR).point(_alpha_lut(opacity))


def glow(
    img: Image.Image,
    box: Sequence[int],
    color=ACCENT,
    opacity: float = GLOW_OPACITY,
    blur: float = GLOW_BLUR,
    radius: float | None = None,
    spread: int = 0,
    offset: tuple[int, int] = (0, 0),
) -> None:
    """Soft light around a rounded rect. Blurred at quarter size, then upscaled."""
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    w, h = x1 - x0, y1 - y0
    mask = _glow_mask(w, h, radius, float(blur), round(opacity, 3), spread)
    pad = int(blur * 2.5) + spread
    img.paste(color, (x0 - pad + offset[0], y0 - pad + offset[1]), mask)


def focus_pill(img: Image.Image, box: Sequence[int], radius: float | None = None, lift: int = 14) -> None:
    """The one highlighted pill: red glow, dark lifted base, sheen fill, hot outline."""
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    glow(img, (x0, y0, x1, y1 + lift), opacity=0.42, blur=GLOW_BLUR, radius=radius, offset=(0, 6))
    glow(img, (x0, y0, x1, y1 + lift), color=STROKE_HI, opacity=0.30, blur=8, radius=radius)
    # dark slab under the pill: it reads as lifted off the surface
    pill(img, (x0, y0 + lift, x1, y1 + lift), fill=FOCUS_BASE, stroke=None, stroke_w=0, radius=radius)
    pill(
        img,
        (x0, y0, x1, y1),
        radius=radius,
        gradient=((0.0, FOCUS_TOP), (0.16, (76, 44, 51)), (0.85, (42, 17, 21)), (1.0, (33, 12, 16))),
        stroke_gradient=((0.0, (248, 136, 156)), (0.1, STROKE_HI), (0.45, (168, 58, 80)),
                         (0.8, (78, 28, 38)), (1.0, (48, 17, 23))),
        stroke_w=2.5,
    )
    # glossy rim: a wider soft highlight hugging the top edge only
    w, h = x1 - x0, y1 - y0
    img.paste((214, 104, 124), (x0, y0), _rim_mask(w, h, radius))


@lru_cache(maxsize=16)
def _rim_mask(w: int, h: int, r: float | None) -> Image.Image:
    ring = round_mask(w, h, r, 7)
    ramp = vgradient(1, h, ((0.0, (150,) * 3), (0.1, (40,) * 3), (0.22, (0,) * 3), (1.0, (0,) * 3)))
    ramp = ramp.convert("L").resize((w, h), Image.NEAREST)
    return ImageChops.multiply(ring, ramp).filter(ImageFilter.GaussianBlur(1.5))


def line(img, xy: Sequence[float], fill, width: int = 2) -> None:
    ImageDraw.Draw(img).line(list(xy), fill=fill, width=width)


def dot(img, center, d: int, fill, ring=None, ring_w: float = 0.0) -> None:
    """Antialiased filled circle with optional outline (``ring``)."""
    cx, cy = center
    x, y = int(round(cx - d / 2)), int(round(cy - d / 2))
    img.paste(fill, (x, y), circle_mask(d))
    if ring is not None and ring_w:
        img.paste(ring, (x, y), circle_mask(d, ring_w))


def rail(img, x: int, y0: int, y1: int, width: int = 3, color=RAIL, fade: int = 120) -> None:
    """Vertical timeline line, fading out towards both ends."""
    h = max(1, y1 - y0)
    f = min(fade, h // 2)
    a = [255] * h
    for i in range(f):
        v = int(255 * (i / f) ** 1.4)
        a[i] = min(a[i], v)
        a[h - 1 - i] = min(a[h - 1 - i], v)
    strip = Image.new("L", (1, h))
    strip.putdata(a)
    img.paste(color, (x - width // 2, y0), strip.resize((width, h), Image.NEAREST))


# -------------------------------------------------------------------- avatars


def _load(src) -> Image.Image | None:
    if src is None:
        return None
    if isinstance(src, Image.Image):
        return src
    try:
        im = Image.open(io.BytesIO(src) if isinstance(src, (bytes, bytearray, memoryview)) else src)
        return im
    except Exception:
        return None


def initials(name: str) -> str:
    parts = [p for p in "".join(c if c.isalnum() or c.isspace() else " " for c in str(name)).split() if p]
    if not parts:
        return "?"
    if not parts[0][0].isascii():  # CJK / Arabic / accented scripts: one glyph reads best
        return parts[0][0].upper()
    if len(parts) == 1:
        return parts[0][:2].upper() if len(parts[0]) > 1 and not parts[0][1].isdigit() else parts[0][:1].upper()
    return (parts[0][0] + parts[1][0]).upper()


def cover_image(src, w: int, h: int) -> Image.Image | None:
    """Decode and center-crop an image to ``w``x``h`` RGB (None if unusable)."""
    im = _load(src)
    if im is None:
        return None
    try:
        if im.format == "JPEG":
            im.draft("RGB", (w, h))
        im = ImageOps.exif_transpose(im) if im.format == "JPEG" else im
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.getbands() or im.mode == "P" else "RGB")
        if im.mode == "RGBA":
            flat = Image.new("RGB", im.size, SURFACE_HI_TOP)
            flat.paste(im, (0, 0), im)
            im = flat
        # faces sit in the upper part of tall photos: centre-top crop for those
        cy = 0.3 if im.height > im.width * 1.1 else 0.42
        return ImageOps.fit(im, (w, h), Image.BICUBIC, centering=(0.5, cy))
    except Exception:
        return None


def placeholder(w: int, h: int, name: str, size: int | None = None) -> Image.Image:
    """Initials on the surface_hi gradient (avatar / cover fallback)."""
    im = vgradient(w, h, ((0.0, (72, 36, 44)), (1.0, SURFACE_HI_BOTTOM))).copy()
    size = size or int(min(w, h) * 0.36)
    draw_text(im, (w / 2, h / 2), initials(name), font("semibold", size), (226, 196, 204), anchor="mm")
    return im


def avatar(src, d: int, name: str = "", stroke=STROKE_REST, stroke_w: float = 1.0) -> Image.Image:
    """Circular avatar as RGBA. Falls back to initials when ``src`` is missing/bad."""
    im = cover_image(src, d, d) or placeholder(d, d, name)
    if stroke is not None and stroke_w:
        im = im.copy()
        im.paste(stroke, (0, 0), circle_mask(d, stroke_w))
    im = im.convert("RGBA")
    im.putalpha(circle_mask(d))
    return im


def paste_avatar(img, center, d: int, src, name: str = "", shadow: bool = False, **kw) -> None:
    cx, cy = center
    x, y = int(round(cx - d / 2)), int(round(cy - d / 2))
    if shadow:
        glow(img, (x + 4, y + 8, x + d + 4, y + d + 8), color=(0, 0, 0), opacity=0.55, blur=14)
    av = avatar(src, d, name, **kw)
    img.paste(av, (x, y), av)


# ----------------------------------------------------------------------- fade


def fade(img: Image.Image, box: Sequence[int], blur: float = 3.0, opacity: float = 0.55,
         ramp: str | None = None, base: Image.Image | None = None) -> None:
    """Push a region back: gaussian blur + blend toward the background.

    ``ramp`` = 'up' / 'down' makes the fade stronger towards that edge.
    """
    x0, y0, x1, y1 = (max(0, int(v)) for v in box)
    x1, y1 = min(x1, img.width), min(y1, img.height)
    if x1 <= x0 or y1 <= y0:
        return
    region = img.crop((x0, y0, x1, y1))
    if blur:  # blur at half size: same look, a quarter of the work
        rw, rh = region.size
        region = (region.resize((max(1, rw // 2), max(1, rh // 2)), Image.BILINEAR)
                  .filter(ImageFilter.GaussianBlur(blur / 2)).resize((rw, rh), Image.BILINEAR))
    under = (base or background(img.width, img.height)).crop((x0, y0, x1, y1))
    if ramp:
        h = y1 - y0
        far = opacity * 0.6
        stops = ((0.0, far), (1.0, opacity)) if ramp == "up" else ((0.0, opacity), (1.0, far))
        col = [int(255 * (stops[0][1] + (stops[1][1] - stops[0][1]) * (y / max(1, h - 1)))) for y in range(h)]
        strip = Image.new("L", (1, h))
        strip.putdata(col)
        mask = strip.resize((x1 - x0, h), Image.NEAREST)
        img.paste(Image.composite(region, under, mask), (x0, y0))
    else:
        img.paste(Image.blend(under, region, opacity), (x0, y0))


# ------------------------------------------------------------ data primitives


def hero(img, xy, text: str, size: int = 96, anchor: str = "ls", glow_opacity: float = 0.55,
         fill=TEXT, tracking: float | None = None) -> float:
    """Big number with the accent halo (the one glowing figure of a card)."""
    fnt = font("bold", size)
    tr = -size * 0.035 if tracking is None else tracking
    if glow_opacity:
        text_glow(img, xy, text, fnt, color=ACCENT, opacity=glow_opacity, blur=max(8, size // 7),
                  anchor=anchor, tracking=tr)
    return draw_text(img, xy, text, fnt, fill, anchor=anchor, tracking=tr)


TRACK = (58, 24, 32)        # empty part of a bar / ring
ACCENT_DIM = (150, 44, 66)  # accent on resting rows


def bar(img, box: Sequence[int], frac: float | None, fill=ACCENT, track=TRACK, glow_it: bool = True) -> None:
    """Thin rounded progress bar. ``frac`` None draws only the track."""
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    pill(img, (x0, y0, x1, y1), fill=track, stroke=None, stroke_w=0)
    if frac is None:
        return
    fx = int(x0 + (x1 - x0) * max(0.0, min(1.0, float(frac))))
    if fx - x0 >= (y1 - y0):
        if glow_it:
            glow(img, (x0, y0, fx, y1), color=fill, opacity=0.45, blur=10)
        pill(img, (x0, y0, fx, y1), fill=fill, stroke=None, stroke_w=0)


@lru_cache(maxsize=48)
def _ring_mask(d: int, width: int, start: float, end: float) -> Image.Image:
    big = Image.new("L", (d * SS, d * SS), 0)
    dr = ImageDraw.Draw(big)
    w = width * SS
    dr.arc((0, 0, d * SS - 1, d * SS - 1), start, end, fill=255, width=w)
    # round caps
    import math
    r = (d * SS - w) / 2
    c = d * SS / 2
    for ang in (start, end):
        a = math.radians(ang)
        x, y = c + r * math.cos(a), c + r * math.sin(a)
        dr.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill=255)
    return big.resize((d, d), Image.BOX)


def ring(img, center, d: int, frac: float, width: int = 24, fill=ACCENT, track=TRACK) -> None:
    """Progress ring starting at 12 o'clock, accent arc with a soft glow."""
    cx, cy = center
    x, y = int(round(cx - d / 2)), int(round(cy - d / 2))
    img.paste(track, (x, y), _ring_mask(d, width, 0.0, 360.0))
    frac = max(0.0, min(1.0, float(frac or 0)))
    if frac <= 0.004:
        return
    end = -90 + 360 * round(frac, 3)
    mask = _ring_mask(d, width, -90.0, float(end))
    q, pad = 4, 48
    roomy = Image.new("L", (d + 2 * pad, d + 2 * pad), 0)
    roomy.paste(mask, (pad, pad))
    small = roomy.resize((roomy.width // q, roomy.height // q), Image.BILINEAR).filter(ImageFilter.GaussianBlur(18 / q))
    halo = small.resize(roomy.size, Image.BILINEAR).point(_alpha_lut(0.55))
    img.paste(fill, (x - pad, y - pad), halo)
    img.paste(fill, (x, y), mask)


def tile(img, box: Sequence[int], lab: str, value: str, *, value_size: int = 44, sub: str = "",
         radius: int = 36, focus: bool = False, value_fill=TEXT) -> None:
    """Glass stat tile: letter-spaced label, big value, optional quiet sub line."""
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    if focus:
        glow(img, (x0, y0, x1, y1), opacity=0.26, blur=22, radius=radius, offset=(0, 4))
        pill(img, (x0, y0, x1, y1), radius=radius,
             gradient=((0.0, (66, 36, 43)), (1.0, (38, 16, 20))),
             stroke_gradient=((0.0, (238, 120, 140)), (0.5, (160, 54, 74)), (1.0, (70, 26, 34))), stroke_w=2)
    else:
        pill(img, (x0, y0, x1, y1), radius=radius)
    w, h = x1 - x0, y1 - y0
    pad = 34
    ly = y0 + 48
    vy = ly + 18 + value_size * 0.78
    if sub and vy + 36 > y1 - 24:  # short tile with a sub line: compact stack, never overlap
        ly = y0 + 40
        value_size = max(24, min(value_size, int((y1 - 24 - 32 - ly - 14) / 0.78)))
        vy = ly + 14 + value_size * 0.78
    label(img, (x0 + pad + 2, ly), fit(lab.upper(), font("semibold", 16), w - 2 * pad, 3.2), size=16)
    vf = fit_size(value, "bold", value_size, max(24, value_size - 16), w - 2 * pad)
    draw_text(img, (x0 + pad, vy), fit(value, vf, w - 2 * pad), vf, value_fill)
    if sub:
        sf = font("medium", 22)
        draw_text(img, (x0 + pad + 1, min(y1 - 24, vy + 36)), fit(sub, sf, w - 2 * pad), sf, TEXT_2)


def kicker(img, xy, text: str, size: int = 17, anchor: str = "ls", fill=TEXT_3) -> float:
    """Accent dot + letter-spaced label (the small header of every card)."""
    x, y = xy
    fnt = font("semibold", size)
    w = text_width(text.upper(), fnt, size * LABEL_TRACKING) + 22
    if anchor[0] == "m":
        x -= w / 2
    elif anchor[0] == "r":
        x -= w
    dot(img, (x + 5, y - size * 0.36), 10, ACCENT)
    label(img, (x + 22, y), text, size=size, fill=fill)
    return w


def ring_avatar(img, center, d: int, src, name: str = "", glow_it: bool = True) -> None:
    """Large avatar with the hot outline ring and red glow (hero portraits)."""
    cx, cy = center
    r = d // 2
    if glow_it:
        glow(img, (cx - r, cy - r, cx + r, cy + r), opacity=0.38, blur=26, offset=(0, 6))
    dot(img, (cx, cy), d + 12, (14, 3, 6))
    dot(img, (cx, cy), d + 6, (0, 0, 0), ring=STROKE_HI, ring_w=2.5)
    paste_avatar(img, (cx, cy), d, src, name, stroke=None)


# ------------------------------------------------------------- owner backdrop

_BACKDROPS: dict = {}


def owner_backdrop(img: Image.Image, raw, strength: float = 0.34, reach: float = 0.8) -> bool:
    """Tasteful owner-uploaded background: wine duotone, soft, fading downwards.

    Keeps every card in the one look while honouring /xplevelbg, /fcover,
    /dcover, /wcover, /acover and /shipcover. Returns False when unusable.
    """
    if not raw:
        return False
    import hashlib
    try:
        key = (hashlib.sha1(bytes(raw)).hexdigest(), img.width, img.height, round(strength, 3), round(reach, 3))
    except TypeError:
        return False
    layer = _BACKDROPS.get(key)
    if layer is None:
        q = 4
        small = cover_image(raw, max(1, img.width // q), max(1, img.height // q))
        if small is None:
            return False
        g = ImageOps.autocontrast(small.convert("L"), cutoff=2)
        tint = ImageOps.colorize(g, black=BG, white=(214, 120, 136), mid=(92, 30, 42))
        tint = tint.filter(ImageFilter.GaussianBlur(0.8)).resize(img.size, Image.BICUBIC)
        h = img.height
        stop = max(2, int(h * reach))
        col = [int(255 * strength * max(0.0, 1 - y / stop) ** 1.3) for y in range(h)]
        strip = Image.new("L", (1, h))
        strip.putdata(col)
        layer = (tint, strip.resize(img.size, Image.NEAREST))
        if len(_BACKDROPS) > 6:
            _BACKDROPS.pop(next(iter(_BACKDROPS)))
        _BACKDROPS[key] = layer
    tint, mask = layer
    img.paste(tint, (0, 0), mask)
    return True


# --------------------------------------------------------------------- encode


def encode(img: Image.Image, fmt: str = "JPEG", quality: int = 82) -> bytes:
    buf = io.BytesIO()
    if fmt.upper() in ("JPG", "JPEG"):
        img.convert("RGB").save(buf, "JPEG", quality=quality, subsampling=2, optimize=False)
    else:
        img.save(buf, "PNG", compress_level=1)
    return buf.getvalue()


def fmt_count(n) -> str:
    """2675 -> '2675', 12500 -> '12.5k', 1_200_000 -> '1.2m'."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return str(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".") + "m"
    if n >= 100_000:
        return f"{n / 1000:.0f}k"
    if n >= 10_000:
        return f"{n / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    return str(n)


def fmt_time(seconds) -> str:
    s = max(0, int(seconds or 0))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
