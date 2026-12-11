"""BEHANC Level Up v6.28.50: pixel-preserving official photo + real XP neighbors.

Only the prepared blank reference and data passed by the existing XP pipeline
are used. This renderer does not fetch Telegram, query DB, or change XP state.
"""
from __future__ import annotations

from functools import lru_cache
import io
import logging
from pathlib import Path
import unicodedata

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

LOG = logging.getLogger('media_guard.xp.glass62850')
HERE = Path(__file__).resolve().parent
REFERENCE = HERE / 'assets' / 'levelup_official_v62845.png'
SIZE = (1536, 864)

# All positions are in original 1536x864 image coordinates. Do not redraw the art.
# Source image deliberately has BLANK input regions rather than demo text.
AREAS = {
    'main_avatar': (130, 348, 307, 525),
    'main_phrase': (354, 410, 747, 478),
    'level_digits': (822, 403, 990, 514),
    'xp_digits': (550, 501, 669, 550),
    'above_avatar': (210, 123, 277, 190),
    'above_text': (300, 106, 786, 196),
    'above_rank': (844, 118, 922, 160),
    'below_avatar': (184, 652, 267, 735),
    'below_text': (292, 650, 779, 741),
    'below_rank': (838, 661, 917, 708),
}

SERIF = (
    '/usr/share/fonts/truetype/croscore/Tinos-Regular.ttf',
    '/usr/share/fonts/truetype/noto/NotoSerif-Regular.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf',
)
SANS = (
    '/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
)
BOLD = (
    '/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
)
ARABIC = ('/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf',)
CJK = ('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',)


@lru_cache(maxsize=72)
def _font(size, style='serif', sample=''):
    choices = SERIF if style == 'serif' else (BOLD if style == 'bold' else SANS)
    if any('\u0600' <= c <= '\u06ff' for c in sample):
        choices = ARABIC + choices
    elif any('\u3000' <= c <= '\u9fff' for c in sample):
        choices = CJK + choices
    for candidate in choices:
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate, max(10, size))
    return ImageFont.load_default(size=size)


@lru_cache(maxsize=1)
def _base():
    with Image.open(REFERENCE) as inp:
        if inp.size != SIZE:
            raise ValueError(f'Official asset size changed: {inp.size}')
        return inp.convert('RGB').copy()


def _clean_text(value, default='', limit=110):
    value = str(value or default)
    return ''.join(' ' if unicodedata.category(c) in ('Cc', 'Cf', 'Zl', 'Zp') else c for c in value).strip()[:limit]


def _fitted(draw, string, max_w, start, floor, style='serif'):
    string = _clean_text(string)
    for size in range(start, floor - 1, -1):
        face = _font(size, style, string)
        if draw.textbbox((0, 0), string, font=face)[2] <= max_w:
            return string, face
    face = _font(floor, style, string)
    while string and draw.textbbox((0, 0), string + '…', font=face)[2] > max_w:
        string = string[:-1]
    return (string + '…') if string else '…', face


def _center(draw, text, cx, cy, face, color, *, stroke_width=0):
    box = draw.textbbox((0, 0), text, font=face, stroke_width=stroke_width)
    x = cx - (box[0] + box[2]) / 2
    y = cy - (box[1] + box[3]) / 2
    draw.text((round(x), round(y)), text, font=face, fill=color, stroke_width=stroke_width)


def _avatar_bytes(value, diam, fallback=True):
    """Decode untrusted profile photo in bounded dimensions; no external I/O."""
    im = None
    if isinstance(value, (bytes, bytearray)) and 0 < len(value) <= 2_000_000:
        try:
            with Image.open(io.BytesIO(value)) as source:
                if source.width * source.height <= 16_000_000:
                    im = ImageOps.fit(ImageOps.exif_transpose(source).convert('RGB'),
                                      (diam, diam), Image.Resampling.LANCZOS, centering=(.5, .40))
        except (OSError, ValueError, SyntaxError):
            pass
    if im is None:
        if not fallback:
            return None
        im = Image.new('RGB', (diam, diam), (24, 25, 28))
        d = ImageDraw.Draw(im)
        d.ellipse((diam*.32, diam*.18, diam*.68, diam*.53), fill=(86, 88, 94))
        d.ellipse((diam*.17, diam*.55, diam*.83, diam*1.16), fill=(86, 88, 94))
        im = im.filter(ImageFilter.GaussianBlur(max(.5, diam*.007)))
    return im


def _paste_avatar(canvas, bytes_value, bbox, *, fade=0):
    # Circular 3x antialiased clipping; never overwrite the glass frame.
    x0, y0, x1, y1 = bbox
    w, h = x1 - x0, y1 - y0
    photo = _avatar_bytes(bytes_value, max(w, h))
    if photo is None:
        return
    photo = photo.resize((w, h), Image.Resampling.LANCZOS)
    aa = 3
    mask = Image.new('L', (w * aa, h * aa), 0)
    md = ImageDraw.Draw(mask)
    inset = 2 * aa
    md.ellipse((inset, inset, w*aa-inset-1, h*aa-inset-1), fill=255)
    mask = mask.resize((w, h), Image.Resampling.LANCZOS)
    if fade:
        mask = mask.point(lambda x: (x*(255-fade))//255)
    canvas.paste(photo, (x0, y0), mask)


def _format_xp(xp):
    xp = int(xp)
    if xp < 0:
        raise ValueError('XP must be nonnegative')
    return f'{xp:,}'.replace(',', '.')


def _neighbor_overlay(canvas, data, avatar, side):
    if not data:
        return  # Never invent a neighboring user when none exists.
    if side not in ('above','below'):
        raise ValueError('Invalid neighbor side')
    avatar_region = AREAS[f'{side}_avatar']
    _paste_avatar(canvas, avatar, avatar_region, fade=48)
    # Neighbors are intentionally blurred like the official artwork (not solid stickers).
    row_layer = Image.new('RGBA', SIZE, (0, 0, 0, 0))
    d = ImageDraw.Draw(row_layer)
    top = side == 'above'
    xx, yy = (305, 111) if top else (297, 653)
    name = _clean_text(data.get('name'), f"ID {data['user_id']}")
    name, nf = _fitted(d, name, 476, 27, 14, 'bold')
    d.text((xx, yy), name, font=nf, fill=(230, 230, 234, 190))
    # Four real identity/data lines, within original blurred neighbor glass.
    username = _identity(data, public_only=True)
    if username:
        handle, hf = _fitted(d, username, 472, 17, 12, 'sans')
        d.text((xx, yy + 30), handle, font=hf, fill=(220, 221, 229, 176))
    d.text((xx, yy + 49), 'Nível ' + str(int(data['level'])),
           font=_font(16, 'sans'), fill=(209, 209, 214, 161))
    d.text((xx, yy + 69), _format_xp(data['xp']) + ' XP',
           font=_font(15, 'sans'), fill=(205, 205, 209, 156))
    rank = data.get('rank')
    if rank is not None:
        rank_str = '#' + str(int(rank))
        rank_str, rf = _fitted(d, rank_str, 83, 25, 14, 'bold')
        _center(d, rank_str, 886 if top else 877, 140 if top else 680,
                rf, (235, 235, 240, 187))
    # Blur only added glyphs; never blur any part of static photograph.
    canvas.alpha_composite(row_layer.filter(ImageFilter.GaussianBlur(1.7)))


def _identity(data, *, public_only=False):
    """Use stored Telegram identity; never fabricate a public @username."""
    username = _clean_text(data.get('username'), '', 70).lstrip('@')
    # Telegram public username syntax, including optional future cases.
    import re
    if re.fullmatch(r'[A-Za-z0-9_]{5,32}', username):
        return '@' + username
    if public_only:
        return ''
    uid = data.get('user_id')
    if isinstance(uid, int) and uid > 0:
        return f'ID {uid}'
    if isinstance(uid, str) and uid.isascii() and uid.isdecimal() and 0 < len(uid) <= 20:
        return 'ID ' + uid
    return 'sem username público'


def _draw_main(canvas, profile, portrait):
    _paste_avatar(canvas, portrait, AREAS['main_avatar'])
    d = ImageDraw.Draw(canvas)
    level = int(profile['level'])
    if level < 0:
        raise ValueError('Level must be nonnegative')
    # The original photographic background and glass contours remain unchanged.
    # Name and handle are genuine values from the XP profile/database.
    label = _clean_text(profile.get('name'), '', 150)
    if not label:
        label = 'Participante'
    label, name_face = _fitted(d, label, 365, 34, 20, 'bold')
    _center(d, label, 545, 369, name_face, (250, 250, 253))
    handle, handle_face = _fitted(d, _identity(profile), 368, 22, 14, 'sans')
    _center(d, handle, 545, 407, handle_face, (213, 217, 227))
    phrase = f'subiu para o nível {level}!'
    phrase, face = _fitted(d, phrase, 378, 36, 23, 'serif')
    _center(d, phrase, 545, 459, face, (248, 246, 251))
    number = str(level)
    number, face = _fitted(d, number, 160, 123, 42, 'serif')
    # Center below static NÍVEL label, within glass ring.
    _center(d, number, 903, 462, face, (250, 250, 253))
    xp = _format_xp(profile['xp'])
    xp, face = _fitted(d, xp, 102, 26, 14, 'serif')
    _center(d, xp, 617, 524, face, (237, 237, 244))


def _compose(profile, portrait=None, above=None, above_avatar=None,
             below=None, below_avatar=None, background_cover=None):
    """Preserve all original pixels outside explicitly dynamic areas."""
    canvas = _base().copy().convert('RGBA')
    # background_cover is retained for backwards-compatible calling signature.
    # It is intentionally ignored: official photo is the mandatory background.
    _neighbor_overlay(canvas, above, above_avatar, 'above')
    _neighbor_overlay(canvas, below, below_avatar, 'below')
    _draw_main(canvas, profile, portrait)
    return canvas.convert('RGB')


def generate_levelup_notice(profile, avatar=None, above=None, above_avatar=None,
                            below=None, below_avatar=None, background_cover=None):
    """Drop-in replacement for v6279; returns JPEG bytes for Telegram send_photo."""
    im = _compose(profile, avatar, above, above_avatar, below, below_avatar, background_cover)
    output = io.BytesIO()
    im.save(output, format='JPEG', quality=96, subsampling=0, optimize=True)
    result = output.getvalue()
    LOG.debug('levelup glass rendered: level=%s bytes=%d', int(profile['level']), len(result))
    return result
