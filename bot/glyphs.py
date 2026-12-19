"""Glyph fallback for every Pillow render in the bot.

On the tablet the only system font is DejaVu, which has no emoji, CJK and
many symbols, so names like "🔥 Fênix" or "李小龙" came out as □ boxes on
every card. ``install()`` teaches ``ImageDraw.text / textbbox / textlength``
to switch font per character cluster, using the Noto fonts the bot already
ships (Unicode, Arabic, CJK, Emoji). Text the primary font can draw takes the
original code path untouched, so ordinary cards render byte-for-byte as before.
"""
from __future__ import annotations

from bisect import bisect_right
from functools import lru_cache
import logging
from pathlib import Path
import struct
import threading
import unicodedata

from PIL import ImageDraw, ImageFont

LOG = logging.getLogger('behanc.glyphs')
FONTS = Path(__file__).resolve().parent / 'rankings_glass_v62844' / 'assets' / 'fonts'
FALLBACK = ('Unicode.ttf', 'Arabic.ttf', 'CJK.ttf', 'Emoji.ttf')
_lock = threading.Lock()
_installed = False


# --------------------------------------------------------------------------
# Which code points a font file really has (TrueType/OpenType cmap 4 and 12).
# --------------------------------------------------------------------------
def _read_cmap(path: str):
    data = Path(path).read_bytes()
    if data[:4] == b'ttcf':
        data_offset = struct.unpack('>I', data[12:16])[0]
    else:
        data_offset = 0
    num_tables = struct.unpack('>H', data[data_offset + 4:data_offset + 6])[0]
    cmap = None
    for i in range(num_tables):
        rec = data_offset + 12 + 16 * i
        tag, _, offset, _ = struct.unpack('>4sIII', data[rec:rec + 16])
        if tag == b'cmap':
            cmap = offset
    if cmap is None:
        return []
    count = struct.unpack('>H', data[cmap + 2:cmap + 4])[0]
    best = None
    for i in range(count):
        platform, encoding, off = struct.unpack('>HHI', data[cmap + 4 + 8 * i:cmap + 12 + 8 * i])
        fmt = struct.unpack('>H', data[cmap + off:cmap + off + 2])[0]
        if fmt == 12 and (platform, encoding) in ((3, 10), (0, 4), (0, 6)):
            best = (12, cmap + off)
            break
        if fmt == 4 and (platform, encoding) in ((3, 1), (0, 3), (0, 1)) and best is None:
            best = (4, cmap + off)
    if best is None:
        return []
    fmt, at = best
    ranges = []
    if fmt == 12:
        groups = struct.unpack('>I', data[at + 12:at + 16])[0]
        for g in range(groups):
            start, end, glyph = struct.unpack('>III', data[at + 16 + 12 * g:at + 28 + 12 * g])
            if glyph or start != end:
                ranges.append((start, end))
    else:
        segs = struct.unpack('>H', data[at + 6:at + 8])[0] // 2
        ends = struct.unpack(f'>{segs}H', data[at + 14:at + 14 + 2 * segs])
        starts = struct.unpack(f'>{segs}H', data[at + 16 + 2 * segs:at + 16 + 4 * segs])
        for s, e in zip(starts, ends):
            if s != 0xFFFF:
                ranges.append((s, e))
    ranges.sort()
    return ranges


@lru_cache(maxsize=64)
def _coverage(path: str):
    try:
        ranges = _read_cmap(path)
    except Exception as exc:  # unreadable font: assume it covers everything
        LOG.debug('cmap unreadable %s: %s', path, type(exc).__name__)
        return None
    return [r[0] for r in ranges], ranges


@lru_cache(maxsize=65536)
def _has(path: str, cp: int) -> bool:
    cov = _coverage(path)
    if cov is None:
        return True
    starts, ranges = cov
    i = bisect_right(starts, cp) - 1
    return i >= 0 and cp <= ranges[i][1]


def _free(ch: str) -> bool:
    # Joiners, variation selectors, spaces and marks never decide the font.
    return ch.isspace() or ch in '‍︎️' or unicodedata.category(ch) in ('Mn', 'Me', 'Cf')


def _clusters(text: str):
    out = []
    for ch in text:
        if out and (unicodedata.combining(ch) or ch in '‍︎️' or out[-1].endswith('‍')
                    or 0x1F3FB <= ord(ch) <= 0x1F3FF):
            out[-1] += ch
        else:
            out.append(ch)
    return out


def _covers(path, cluster):
    return all(_free(ch) or _has(path, ord(ch)) for ch in cluster)


@lru_cache(maxsize=256)
def _fallback_font(name: str, size: int):
    try:
        return ImageFont.truetype(str(FONTS / name), size)
    except OSError:  # missing/corrupt font file must not crash a render
        return ImageFont.load_default()


def _emoji(cluster):
    return any(ord(c) >= 0x1F000 or c == '️' or 0x2600 <= ord(c) <= 0x27BF for c in cluster)


def runs(text: str, font):
    """[(font, text), ...] or None when the primary font covers everything."""
    path = getattr(font, 'path', None)
    if not isinstance(path, str) or not text or not FONTS.is_dir():
        return None
    if all(_free(ch) or _has(path, ord(ch)) for ch in text):
        return None
    size = int(getattr(font, 'size', 12))
    out = []
    for cluster in _clusters(text):
        chosen = font
        if not _covers(path, cluster):
            order = ('Emoji.ttf',) + FALLBACK[:3] if _emoji(cluster) else FALLBACK
            for name in order:
                candidate = str(FONTS / name)
                if Path(candidate).is_file() and _covers(candidate, cluster):
                    chosen = _fallback_font(name, size)
                    break
        if out and out[-1][0] is chosen:
            out[-1] = (chosen, out[-1][1] + cluster)
        else:
            out.append((chosen, cluster))
    return out if len(out) > 1 or out[0][0] is not font else None


# --------------------------------------------------------------------------
# Patched ImageDraw methods.
# --------------------------------------------------------------------------
def _baseline(font, y, vertical):
    ascent, descent = font.getmetrics()
    return {
        'a': y + ascent, 't': y + ascent, 'm': y + (ascent - descent) / 2,
        's': y, 'd': y - descent, 'b': y - descent,
    }.get(vertical, y + ascent)


def _layout(draw, xy, text, font, anchor, kwargs):
    parts = runs(text, font)
    if parts is None:
        return None
    anchor = anchor or 'la'
    horizontal, vertical = anchor[0], anchor[1] if len(anchor) > 1 else 'a'
    measure = {k: v for k, v in kwargs.items() if k in ('direction', 'features', 'language', 'stroke_width')}
    widths = [f.getlength(t, **{k: v for k, v in measure.items() if k != 'stroke_width'}) for f, t in parts]
    total = sum(widths)
    x = xy[0] - {'l': 0, 'm': total / 2, 'r': total}.get(horizontal, 0)
    base = _baseline(font, xy[1], vertical)
    placed = []
    for (f, t), w in zip(parts, widths):
        placed.append(((x, base), t, f))
        x += w
    return placed


def install() -> None:
    global _installed
    with _lock:
        if _installed:
            return
        _installed = True
    original_text = ImageDraw.ImageDraw.text
    original_bbox = ImageDraw.ImageDraw.textbbox
    original_length = ImageDraw.ImageDraw.textlength

    def text(self, xy, text, fill=None, font=None, anchor=None, *args, **kwargs):
        if args or not isinstance(text, str) or '\n' in text or font is None:
            return original_text(self, xy, text, fill, font, anchor, *args, **kwargs)
        try:
            placed = _layout(self, xy, text, font, anchor, kwargs)
        except Exception:
            placed = None
        if placed is None:
            return original_text(self, xy, text, fill, font, anchor, **kwargs)
        for at, value, f in placed:
            original_text(self, at, value, fill, f, 'ls', **kwargs)
        return None

    def textbbox(self, xy, text, font=None, anchor=None, *args, **kwargs):
        if args or not isinstance(text, str) or '\n' in text or font is None:
            return original_bbox(self, xy, text, font, anchor, *args, **kwargs)
        try:
            placed = _layout(self, xy, text, font, anchor, kwargs)
        except Exception:
            placed = None
        if placed is None:
            return original_bbox(self, xy, text, font, anchor, **kwargs)
        boxes = [original_bbox(self, at, value, f, 'ls', **kwargs) for at, value, f in placed]
        return (min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes))

    def textlength(self, text, font=None, *args, **kwargs):
        if args or not isinstance(text, str) or font is None:
            return original_length(self, text, font, *args, **kwargs)
        parts = runs(text, font)
        if parts is None:
            return original_length(self, text, font, **kwargs)
        return sum(original_length(self, value, f, **kwargs) for f, value in parts)

    ImageDraw.ImageDraw.text = text
    ImageDraw.ImageDraw.textbbox = textbbox
    ImageDraw.ImageDraw.textlength = textlength
    LOG.info('Glyph fallback active · emoji, CJK, árabe e símbolos nos cards')
