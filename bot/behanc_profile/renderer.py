"""BEHANC /profile. Fixed photo templates, mutable data only.

Uses the approved screenshots as the foundation and substitutes only portrait,
name, status text, biography and optional username.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import unicodedata

from PIL import Image, ImageDraw, ImageFont, ImageOps

_ASSETS = Path(__file__).resolve().parent / 'assets'
_WITH_USERNAME = _ASSETS / 'clean_with_username.png'
_WITHOUT_USERNAME = _ASSETS / 'clean_without_username.png'

_WIDTH = 864
_WHITE = (249, 249, 252)
_MUTED = (164, 164, 169)
# Fine-tuned to sit inside the silver circular frame without overspill.
_PORTRAIT = {'with': (432, 269, 149), 'without': (432, 272, 149)}
_CROP_WITH = (0, 70, 864, 1415)
_CROP_WITHOUT = (0, 70, 864, 1320)
_STATUS = 'last seen recently'
_STATUS_Y = {'with': 552, 'without': 555}

@dataclass(frozen=True)
class Profile:
    name: str
    username: str | None = None
    bio: str | None = None
    avatar: bytes | None = None

@lru_cache(maxsize=64)
def _font(size: int, bold: bool = False):
    names = (
        ('/usr/share/fonts/opentype/inter/InterDisplay-Bold.otf',
         '/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Bold.ttf',
         '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf')
        if bold else
        ('/usr/share/fonts/opentype/inter/Inter-Regular.otf',
         '/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Regular.ttf',
         '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
    )
    for path in names:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except (OSError, ValueError):
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _visual_text(text):
    value = str(text or '').strip()
    if value and all(unicodedata.category(ch) in ('Cf', 'Mn', 'Me', 'Cc', 'Zs') for ch in value):
        return ''
    return value


def _text_width(draw, text, font):
    b = draw.textbbox((0, 0), text, font=font)
    return b[2] - b[0]


def _fit_text(draw, value, max_width, initial=67, minimum=28, bold=False):
    for size in range(initial, minimum - 1, -1):
        f = _font(size, bold)
        if _text_width(draw, value, f) <= max_width:
            return value, f
    f = _font(minimum, bold)
    symbols = list(value)
    while symbols and _text_width(draw, ''.join(symbols) + '…', f) > max_width:
        symbols.pop()
    return ''.join(symbols) + ('…' if symbols else ''), f


def _wordwrap(draw, text, font, max_width, max_lines):
    result = []
    for paragraph in str(text).splitlines():
        if not paragraph.strip():
            continue
        current = ''
        for word in paragraph.split(' '):
            candidate = (current + ' ' + word).strip()
            if _text_width(draw, candidate, font) <= max_width:
                current = candidate
                continue
            if current:
                result.append(current)
                current = ''
            for character in word:
                if current and _text_width(draw, current + character, font) > max_width:
                    result.append(current)
                    current = ''
                current += character
        if current:
            result.append(current)
    if len(result) > max_lines:
        result = result[:max_lines]
        last = list(result[-1])
        while last and _text_width(draw, ''.join(last) + '…', font) > max_width:
            last.pop()
        result[-1] = ''.join(last) + '…'
    return result


def _make_avatar(profile: Profile, diameter: int) -> Image.Image:
    if profile.avatar:
        try:
            with Image.open(BytesIO(profile.avatar)) as raw:
                raw.verify()
            with Image.open(BytesIO(profile.avatar)) as raw:
                if raw.width * raw.height > 28_000_000:
                    raise ValueError('portrait_exceeds_pixel_budget')
                rgb = ImageOps.exif_transpose(raw).convert('RGB')
                return ImageOps.fit(rgb, (diameter, diameter), method=Image.Resampling.LANCZOS, centering=(.5, .5))
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    picture = Image.new('RGB', (diameter, diameter), (74, 147, 249))
    name = _visual_text(profile.name)
    first = next((c.upper() for c in name if unicodedata.category(c)[0] not in ('C','M','Z')), '')
    if first:
        d = ImageDraw.Draw(picture)
        initial, f = _fit_text(d, first, diameter * .72, 132, 58, True)
        bb = d.textbbox((0, 0), initial, font=f)
        d.text(((diameter - (bb[2]-bb[0]))/2 - bb[0], (diameter - (bb[3]-bb[1]))/2 - bb[1] - 2), initial, font=f, fill=(255, 255, 255))
    return picture


def _apply_avatar(base: Image.Image, profile: Profile, has_username: bool):
    """Cover the entire old portrait but preserve the original metallic rim.

    Painting an undersized circle leaves a visible crescent of the example
    person's photograph. Painting a larger one erases the reference's rim.
    Two independent masks address both issues without distorting the photo.
    """
    x, y, radius = _PORTRAIT['with' if has_username else 'without']
    diameter = 2 * radius
    source = _make_avatar(profile, diameter)
    # Preserve a small copy of the untouched reference's rim.
    margin = 9
    box = (x-radius-margin, y-radius-margin, x+radius+margin, y+radius+margin)
    rim_source = base.crop(box)
    aa = 4
    mask = Image.new('L', (diameter*aa, diameter*aa), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, diameter*aa-1, diameter*aa-1), fill=255)
    mask = mask.resize((diameter,diameter),Image.Resampling.LANCZOS)
    base.paste(source, (x-radius,y-radius), mask)
    # Restore only the silver boundary (not the example portrait).
    width = diameter + 2*margin
    ring = Image.new('L',(width*aa,width*aa),0)
    rd=ImageDraw.Draw(ring)
    rd.ellipse((0,0,width*aa-1,width*aa-1),fill=255)
    inner = (radius - 2)*aa
    rd.ellipse((width*aa//2-inner,width*aa//2-inner,
                width*aa//2+inner,width*aa//2+inner),fill=0)
    ring=ring.resize((width,width),Image.Resampling.LANCZOS)
    base.paste(rim_source,box[:2],ring)


def render(profile: Profile) -> bytes:
    username = str(profile.username or '').strip().lstrip('@')
    has_username = bool(username)
    path = _WITH_USERNAME if has_username else _WITHOUT_USERNAME
    with Image.open(path) as raw:
        if raw.size != (864, 1536):
            raise ValueError('BEHANC template dimensions changed')
        base = raw.convert('RGB')

    _apply_avatar(base, profile, has_username)
    d = ImageDraw.Draw(base)

    name = _visual_text(profile.name)
    if name:
        label, f = _fit_text(d, name, 694, initial=68, minimum=28, bold=True)
        bb = d.textbbox((0, 0), label, font=f)
        top = 447 if has_username else 450
        d.text(((_WIDTH - (bb[2] - bb[0])) / 2 - bb[0], top - bb[1]), label, font=f, fill=_WHITE)

    status_font = _font(32, False)
    status_bb = d.textbbox((0, 0), _STATUS, font=status_font)
    d.text(((_WIDTH - (status_bb[2] - status_bb[0])) / 2 - status_bb[0], _STATUS_Y['with' if has_username else 'without'] - status_bb[1]), _STATUS, font=status_font, fill=_MUTED)

    biography = _visual_text(profile.bio)
    if biography:
        f = _font(31)
        lines = _wordwrap(d, biography, f, 647, 2)
        start_y = 870 if has_username else 899
        for i, line in enumerate(lines):
            d.text((95, start_y + 47 * i), line, font=f, fill=_WHITE)
    if has_username:
        value, f = _fit_text(d, '@' + username, 592, initial=33, minimum=23, bold=False)
        d.text((95, 1042), value, font=f, fill=_WHITE)

    crop = _CROP_WITH if has_username else _CROP_WITHOUT
    result = base.crop(crop)
    output = BytesIO()
    result.save(output, format='PNG', optimize=True)
    return output.getvalue()
