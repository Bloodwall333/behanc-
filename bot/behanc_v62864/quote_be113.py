"""BEHANC QUOTE — replies-only photographic quote renderer. No network services.

Assets are original user-supplied images. Only the right text area and blend
are drawn at runtime. Source authors and user quotations are never fabricated.
"""
from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageOps
import io
import random
import re
import threading

SIZE = (1536, 720)
ASSETS = Path(__file__).with_name('quote_assets_be113')
FILES = tuple(f'portrait_{i}.jpg' for i in range(1, 6))
_LAST = None
_LOCK = threading.Lock()


def _portrait_path():
    global _LAST
    with _LOCK:
        options = [name for name in FILES if name != _LAST]
        pick = random.choice(options or list(FILES))
        _LAST = pick
    return ASSETS / pick


def _font(size: int, bold=False):
    options = (
        ['/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
         '/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf',
         '/system/fonts/Roboto-Bold.ttf'] if bold else
        ['/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
         '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf',
         '/system/fonts/Roboto-Regular.ttf']
    )
    for item in options:
        if Path(item).is_file():
            return ImageFont.truetype(item, size)
    try:
        return ImageFont.truetype('DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf', size)
    except OSError:
        return ImageFont.load_default()


def _sanitize(text):
    # Preserve actual text, including Unicode and punctuation, but reject
    # control characters that cannot render or can spoof line positioning.
    raw = str(text or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    return ''.join(ch for ch in raw if ch == '\n' or ch == '\t' or ord(ch) >= 32)


def _wrap(draw, text, font, max_width):
    lines = []
    for paragraph in text.split('\n'):
        if not paragraph.strip():
            lines.append('')
            continue
        line = ''
        for word in paragraph.split():
            probe = (line + ' ' + word).strip()
            if draw.textlength(probe, font=font) <= max_width:
                line = probe
                continue
            if line:
                lines.append(line)
                line = ''
            if draw.textlength(word, font=font) <= max_width:
                line = word
                continue
            chunk = ''
            for char in word:
                if chunk and draw.textlength(chunk + char, font=font) > max_width:
                    lines.append(chunk)
                    chunk = char
                else:
                    chunk += char
            line = chunk
        if line:
            lines.append(line)
    return lines


def _fit(draw, text, max_width, max_height):
    # Keep text readable. No clipped or silently truncated content.
    for size in (77, 72, 67, 61, 55, 49, 44, 39, 35, 32, 29):
        f = _font(size, True)
        lines = _wrap(draw, text, f, max_width)
        leading = round(size * 1.23)
        if len(lines) * leading <= max_height:
            return lines, f, leading
    raise ValueError('quote too long for the photographic card; use a shorter reply')


def _fitted_label(draw, raw, *, size, width, bold=False):
    label = str(raw or '').strip()
    face = _font(size, bold)
    if draw.textlength(label, font=face) <= width:
        return label, face
    while label and draw.textlength(label + '…', font=face) > width:
        label = label[:-1]
    return label + '…', face


def render_quote(text, author, username=None):
    body = _sanitize(text)
    if not body:
        raise ValueError('reply to a text message with q')
    if len(body) > 600:
        raise ValueError('quote too long; maximum 600 characters')
    author = _sanitize(author).replace('\n', ' ').strip() or 'User'
    handle = str(username or '').strip().lstrip('@')
    if handle and not re.fullmatch(r'[A-Za-z0-9_]{5,32}', handle):
        handle = ''

    with Image.open(_portrait_path()) as source:
        portrait = ImageOps.exif_transpose(source).convert('RGB')
        # Preserve the original painting on left, while alternate portraits
        # are center-cropped to the same fixed 760x720 photo area.
        portrait = ImageOps.fit(portrait, (796, 720), method=Image.Resampling.LANCZOS,
                                centering=(0.5, 0.45))
    im = Image.new('RGB', SIZE, (2, 3, 7))
    im.paste(portrait, (0, 0))
    # Faded seam: preserve the photo and blend to a completely dark text panel.
    seam = Image.new('RGBA', SIZE, (0, 0, 0, 0))
    pixels = seam.load()
    for x in range(615, 836):
        a = int(255 * (x - 615) / (835 - 615))
        for y in range(720):
            pixels[x, y] = (2, 3, 7, a)
    image = im.convert('RGBA')
    image.alpha_composite(seam)
    d = ImageDraw.Draw(image)
    # Same original geometry and visual hierarchy, with corrected brand.
    d.text((780, 65), 'BEHANC QUOTE', font=_font(19, True), fill=(184, 189, 205))
    d.rounded_rectangle((780, 99, 845, 105), radius=3, fill=(136, 158, 255))
    d.text((746, 149), '“', font=_font(81, True), fill=(136, 158, 255))
    d.text((1414, 510), '”', font=_font(81, True), fill=(136, 158, 255))
    lines, font, lead = _fit(d, body, 649, 355)
    y = 180 + max(0, (365 - len(lines) * lead) // 2)
    for line in lines:
        d.text((797, y), line, font=font, fill=(246, 246, 250), stroke_width=0)
        y += lead
    name, nf = _fitted_label(d, '— ' + author, size=32, width=610, bold=True)
    d.text((782, 574), name, font=nf, fill=(246, 246, 250))
    if handle:
        username_text, uf = _fitted_label(d, '@' + handle, size=22, width=610)
        d.text((821, 621), username_text, font=uf, fill=(145, 162, 239))
    # No corner logo, watermark or caption.
    bio = io.BytesIO()
    image.convert('RGB').save(bio, 'JPEG', quality=93, optimize=True, subsampling=0)
    return bio.getvalue()
