"""BEHANC QUOTE — minimal black quote card (1200x630) with the author's real avatar."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageOps
import io
import re

SIZE = (1200, 630)
FONTS = Path(__file__).with_name('quote_fonts')
MAX_W = 800
MAX_LINES = 7
AVATAR = 64
FALLBACK_BG = (123, 104, 217)
_EMOJI = re.compile('[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0000FE0F\U0000200D\U0001F1E6-\U0001F1FF]')


@lru_cache(maxsize=32)
def _font(size: int, bold=False):
    names = ['Inter-Bold.otf' if bold else 'Inter-Regular.otf']
    paths = [FONTS / n for n in names] + [
        Path('/usr/share/fonts/opentype/inter') / names[0],
        Path('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf' if bold else '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'),
    ]
    for p in paths:
        if p.is_file():
            return ImageFont.truetype(str(p), size)
    return ImageFont.load_default()


def _sanitize(text):
    raw = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
    raw = _EMOJI.sub('', raw)
    raw = ''.join(ch for ch in raw if ch == '\n' or ord(ch) >= 32)
    return re.sub(r'[ \t]+', ' ', re.sub(r'\n{2,}', '\n', raw)).strip()


def _wrap(draw, text, font, width):
    lines = []
    for para in text.split('\n'):
        line = ''
        for word in para.split():
            probe = (line + ' ' + word).strip()
            if draw.textlength(probe, font=font) <= width:
                line = probe
                continue
            if line:
                lines.append(line)
            line = ''
            for ch in word:
                if line and draw.textlength(line + ch, font=font) > width:
                    lines.append(line)
                    line = ''
                line += ch
        if line:
            lines.append(line)
    return lines


def _fit(draw, text):
    quoted = '\u201c' + text + '\u201d'
    for size in range(54, 31, -2):
        f = _font(size, True)
        lines = _wrap(draw, quoted, f, MAX_W)
        if len(lines) <= 4 or (size <= 32 and len(lines) <= MAX_LINES):
            return lines[:MAX_LINES], f, round(size * 1.2)
    f = _font(32, True)
    lines = _wrap(draw, quoted, f, MAX_W)
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES]
        lines[-1] = lines[-1].rstrip('\u201d').rstrip()[:-1] + '\u2026\u201d'
    return lines, f, 38


def _ellipsize(draw, s, font, width):
    if draw.textlength(s, font=font) <= width:
        return s
    while s and draw.textlength(s + '\u2026', font=font) > width:
        s = s[:-1]
    return s + '\u2026'


def _avatar(photo: bytes | None, name: str):
    big = AVATAR * 4
    mask = Image.new('L', (big, big), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, big - 1, big - 1), fill=255)
    mask = mask.resize((AVATAR, AVATAR), Image.Resampling.LANCZOS)
    img = None
    if photo:
        try:
            with Image.open(io.BytesIO(photo)) as src:
                img = ImageOps.fit(ImageOps.exif_transpose(src).convert('RGB'), (AVATAR, AVATAR),
                                   method=Image.Resampling.LANCZOS)
        except Exception:
            img = None
    if img is None:
        img = Image.new('RGB', (big, big), FALLBACK_BG)
        letter = (_sanitize(name)[:1] or '?').upper()
        d = ImageDraw.Draw(img)
        d.text((big / 2, big / 2), letter, font=_font(big // 2), fill='white', anchor='mm')
        img = img.resize((AVATAR, AVATAR), Image.Resampling.LANCZOS)
    out = Image.new('RGBA', (AVATAR, AVATAR))
    out.paste(img, (0, 0), mask)
    return out


def render_quote(text, author, username=None, avatar: bytes | None = None):
    body = _sanitize(text)
    if not body:
        raise ValueError('reply to a text message with /q')
    if len(body) > 600:
        raise ValueError('too long for a quote. 600 characters max')
    author = _sanitize(author).replace('\n', ' ') or 'User'
    handle = str(username or '').strip().lstrip('@')
    if handle and not re.fullmatch(r'[A-Za-z0-9_]{4,32}', handle):
        handle = ''

    image = Image.new('RGB', SIZE, (0, 0, 0))
    d = ImageDraw.Draw(image)
    lines, font, lead = _fit(d, body)
    nf, uf = _font(24), _font(20)
    name = _ellipsize(d, author, nf, 420)
    user = _ellipsize(d, '@' + handle, uf, 420) if handle else ''
    gap = 40
    text_h = lead * len(lines)
    total = text_h + gap + AVATAR
    y = (SIZE[1] - total) // 2
    for line in lines:
        d.text((SIZE[0] // 2, y + lead // 2), line, font=font, fill='white', anchor='mm')
        y += lead
    y += gap
    label_w = max(d.textlength(name, font=nf), d.textlength(user, font=uf) if user else 0)
    row_w = AVATAR + 16 + label_w
    x = int((SIZE[0] - row_w) // 2)
    image.paste(_avatar(avatar, author), (x, y), _avatar(avatar, author))
    tx = x + AVATAR + 16
    if user:
        d.text((tx, y + 6), name, font=nf, fill='white', anchor='lt')
        d.text((tx, y + 38), user, font=uf, fill=(138, 138, 138), anchor='lt')
    else:
        d.text((tx, y + AVATAR // 2), name, font=nf, fill='white', anchor='lm')
    bio = io.BytesIO()
    image.save(bio, 'PNG', optimize=True)
    return bio.getvalue()
