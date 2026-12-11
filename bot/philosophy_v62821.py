"""BEHANC philosophy: minimal left portrait + sourced text + author."""
from __future__ import annotations

from functools import lru_cache
import io
from pathlib import Path
import re
import unicodedata
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

VERSION = '6.28.27'
PACKAGE = Path(__file__).resolve().parent
DEFAULT_PORTRAIT = PACKAGE/'philosophy_assets_v62821/reference_portrait.jpg'

def choose_quote(recent=(), rng=None, *, data_dir=None, chat_id=None):
    from .philosophy_live_v62823 import choose_quote as choose_sourced
    return choose_sourced(recent, rng, data_dir=data_dir, chat_id=chat_id)


def cover_path(data_dir,chat_id):
    return Path(data_dir)/'philosophy_v62821'/f'{int(chat_id)}_cover.jpg'


def portrait_path(data_dir,chat_id):
    return Path(data_dir)/'philosophy_v62821'/f'{int(chat_id)}_portrait.jpg'


def choose_art(data_dir,chat_id):
    portrait=portrait_path(data_dir,chat_id)
    try:
        selected=portrait if portrait.is_file() and not portrait.is_symlink() and 500<=portrait.stat().st_size<=3_000_000 else DEFAULT_PORTRAIT
        left=selected.read_bytes()
    except (OSError,ValueError):
        left=None
    cover=cover_path(data_dir,chat_id)
    try:
        top=cover.read_bytes() if cover.is_file() and not cover.is_symlink() and 500<=cover.stat().st_size<=3_000_000 else None
    except (OSError,ValueError):
        top=None
    return left,top


@lru_cache(maxsize=128)
def face(size, kind):
    import os
    size=max(15,min(100,int(size)))
    custom=os.getenv('BEHANC_F_PHILOSOPHY_FONT','').strip()
    candidates=[]
    if custom and Path(custom).is_absolute() and custom.endswith(('.ttf','.otf')):
        candidates.append(custom)
    if kind in ('italic','serif'):
        candidates += [
            '/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf',
            '/usr/share/fonts/truetype/liberation2/LiberationSerif-Italic.ttf',
            '/usr/share/fonts/truetype/noto/NotoSerif-Italic.ttf',
            '/usr/share/fonts/opentype/ebgaramond/EBGaramond12-Italic.otf',
            '/system/fonts/NotoSerif-Italic.ttf',
            '/data/data/com.termux/files/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf',
            'DejaVuSerif-Italic.ttf','LiberationSerif-Italic.ttf']
    else:
        candidates += [
            '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
            '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf',
            '/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf',
            '/system/fonts/NotoSans-Regular.ttf',
            '/data/data/com.termux/files/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
            'DejaVuSans.ttf']
    for candidate in candidates:
        try:
            font=ImageFont.truetype(candidate,size)
            if font.getbbox('Filosofia')[2]-font.getbbox('Filosofia')[0] >= size*2:
                return font
        except (OSError,ValueError):
            continue
    font=ImageFont.load_default(size=size)
    if font.getbbox('Filosofia')[2]-font.getbbox('Filosofia')[0] < size*2:
        raise RuntimeError('Fonte fallback sem escala adequada')
    return font


def _width(draw,text,ft):
    return ft.getlength(text)


def _text_clean(text):
    text=''.join(ch for ch in str(text or '') if unicodedata.category(ch) not in ('Cc','Cf'))
    text=' '.join(text.split()).strip(' "“”«»')
    return text


def _picture(raw,size,*,contrast=1.08,center=(.5,.33)):
    with Image.open(io.BytesIO(raw)) as im:
        if im.width*im.height>20_000_000 or im.width<120 or im.height<120:
            raise ValueError('invalid picture dimensions')
        pic=ImageOps.fit(ImageOps.exif_transpose(im).convert('RGB'),size,Image.Resampling.LANCZOS,centering=center)
        return ImageEnhance.Contrast(ImageOps.grayscale(pic).convert('RGB')).enhance(contrast)


def _split_sentences(text):
    parts=re.split(r'(?<=[.!?…])\s+', text)
    return [p.strip() for p in parts if p.strip()]


def _wrap(draw,text,ft,max_width):
    words=text.split()
    lines=[]; line=''
    for word in words:
        probe=(line+' '+word).strip()
        if line and _width(draw,probe,ft)>max_width:
            lines.append(line)
            line=word
        else:
            line=probe
    if line:
        lines.append(line)
    return lines


def _fit_sentential(draw, text, width, max_height):
    """Prefer a complete quotation, then a whole-sentence excerpt.

    Never fabricate punctuation or silently cut a sentence halfway through.
    Font range is about 10% below v6.28.26 (58->52, 42->38).
    """
    text = _text_clean(text)
    if not text:
        raise ValueError('Filosofia vazia; imagem não será publicada')
    sizes = range(52, 26, -1)  # BEHANC_CONTENT_RECOVERY_62854
    # Phase 1: render complete quotation at the largest size that fits.
    for size in sizes:
        ft = face(size, 'italic')
        step = round(size * 1.28)
        lines = _wrap(draw, text, ft, width)
        if len(lines) * step <= max_height:
            return lines, ft, step
    # Phase 2: retain only complete sentences, preserving original wording.
    sentences = _split_sentences(text)
    for size in sizes:
        ft = face(size, 'italic')
        step = round(size * 1.28)
        best = None
        prefix = []
        for sentence in sentences:
            # A sentence fragment without terminal punctuation is not a safe ending.
            if not re.search(r'[.!?]["”»]*$', sentence):
                break
            prefix.append(sentence)
            lines = _wrap(draw, ' '.join(prefix), ft, width)
            if len(lines) * step <= max_height:
                best = lines
            else:
                break
        if best:
            return best, ft, step
    # Better to decline a single unreasonably long sentence than to fake a quote.
    raise ValueError('Passagem sem encerramento completo que caiba no cartão')


def render_quote(item, *, portrait=None, cover=None):
    """1536x864. Only grayscale portrait, italic philosophy and gold signature.

    The cover argument remains for compatibility with /fcover, but is not used.
    """
    W, H = 1536, 864
    bg = Image.new('RGB', (W, H), (4, 5, 8))
    raw = portrait if portrait is not None else DEFAULT_PORTRAIT.read_bytes()
    try:
        photo = _picture(raw, (616, H), contrast=1.12)
    except (OSError, ValueError, Image.DecompressionBombError):
        photo = Image.new('RGB', (616, H), (28, 29, 33))
    bg.paste(photo, (0, 0))
    # Natural dark transition without overlaying a banner or heading.
    veil = Image.new('RGBA', (118, H), (0, 0, 0, 0))
    vd = ImageDraw.Draw(veil)
    for x in range(118):
        vd.line((x, 0, x, H), fill=(4, 5, 8, min(255, int(x * 2.45))))
    bg.paste(Image.alpha_composite(bg.convert('RGBA').crop((548, 0, 666, H)), veil).convert('RGB'), (548, 0))
    ImageDraw.Draw(bg).rectangle((666, 0, W, H), fill=(4, 5, 8))
    draw = ImageDraw.Draw(bg)

    x, usable = 730, 738
    lines, ft, step = _fit_sentential(draw, item.get('text'), usable, 540)
    if not lines:
        raise ValueError('Filosofia não possui linhas para renderizar')
    # Measure actual glyph extents, not a fixed footer baseline.
    last_bbox = draw.textbbox((0, 0), lines[-1], font=ft)
    last_ink_bottom = (len(lines) - 1) * step + last_bbox[3]
    author = '— ' + (_text_clean(item.get('author')) or 'Autoria não identificada')
    author_ft = face(28, 'regular')
    while _width(draw, author, author_ft) > usable and author_ft.size > 20:
        author_ft = face(author_ft.size - 1, 'regular')
    if _width(draw, author, author_ft) > usable:
        raise ValueError('Nome do autor excede a largura do cartão')
    author_bbox = draw.textbbox((0, 0), author, font=author_ft)
    author_height = author_bbox[3] - author_bbox[1]
    gap = 24
    full_height = last_ink_bottom + gap + author_height
    # Center quote + author as a single typographic composition.
    top = max(80, round((H - full_height) / 2) - 5)
    signature_y = round(top + last_ink_bottom + gap - author_bbox[1])
    if signature_y + author_bbox[3] > H - 70:
        raise ValueError('Bloco filosófico excede margem inferior')
    for index, line in enumerate(lines):
        draw.text((x, top + index * step), line, font=ft, fill=(243, 244, 247))
    draw.text((x, signature_y), author, font=author_ft, fill=(227, 191, 100))
    b = io.BytesIO()
    bg.save(b, 'JPEG', quality=92, optimize=True)
    return b.getvalue()
