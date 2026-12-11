"""Media Guard /w Black Glass v6.27.26.

Pure image renderer. No DB access, Telegram mutations, or changes to XP formulas.
Uses the user-supplied gothic imagery; no legacy ultraviolet banner is used.
"""
from __future__ import annotations

from functools import lru_cache
from io import BytesIO
import logging
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from .xp_engine import calculate_progress

VERSION = "W_BLACKGLASS_RENDERER_v62726"
W, H = 1440, 1800
DIR = Path(__file__).resolve().parent / "assets"
BG = DIR / "background_original_v62726.jpg"
HERO = DIR / "hero_original_v62726.jpg"
LOG = logging.getLogger("media_guard.xp.blackglass")


@lru_cache(maxsize=40)
def _font(size: int, kind="sans"):
    if kind == "serif":
        candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
            "/usr/share/fonts/truetype/noto/NotoSerif-Regular.ttf",
            "/system/fonts/NotoSerif-Regular.ttf",
        ]
    elif kind == "semibold":
        candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/system/fonts/NotoSans-Bold.ttf",
        ]
    else:
        candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/system/fonts/NotoSans-Regular.ttf",
        ]
    for candidate in candidates:
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def _paste_rounded(canvas, fragment, box, radius):
    left, top, right, bottom = box
    mask = Image.new("L", (right-left, bottom-top), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, right-left-1, bottom-top-1), radius=radius, fill=255)
    canvas.paste(fragment, (left, top), mask)


@lru_cache(maxsize=1)
def _base_layers():
    """Calculate and cache expensive static assets and full-size blur once per process."""
    if not BG.is_file() or not HERO.is_file():
        raise FileNotFoundError("Missing Black Glass /w image assets")
    with Image.open(BG) as original:
        # Keep the user-supplied figure, occult symbol and lettering perceptible.
        source = ImageOps.fit(original.convert("RGB"), (W, H), Image.Resampling.LANCZOS,
                              centering=(0.50, 0.44))
    canvas = Image.blend(source, Image.new("RGB", (W, H), (0, 0, 0)), .60)
    # Extra darkening in the list portion keeps even bright original details legible.
    shading = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ds = ImageDraw.Draw(shading)
    for row_y in range(435, H, 10):
        mix = max(0.0, min(1.0, (row_y - 435) / 700.0))
        alpha = int(42 + 35 * mix)
        ds.rectangle((0, row_y, W, min(H, row_y + 10)), fill=(0, 0, 0, alpha))
    canvas = Image.alpha_composite(canvas.convert("RGBA"), shading).convert("RGB")

    # Precisely reuses the top section of the user's black ranking reference.
    # This is only header artwork, not a static copy of any rank or user data.
    with Image.open(HERO) as img:
        hero = img.convert("RGB")
        hh = round(hero.height * W / hero.width)
        hero = hero.resize((W, hh), Image.Resampling.LANCZOS)
    canvas.paste(hero, (0, 0))
    # Blend bottom seam softly into the dynamic background.
    hh = hero.height
    seam = 38
    if hh > seam:
        blendpart = canvas.crop((0, hh-seam, W, hh))
        with Image.open(BG) as orig:
            under = ImageOps.fit(orig.convert("RGB"), (W, H), Image.Resampling.LANCZOS,
                                 centering=(0.50, 0.44)).crop((0,hh-seam,W,hh))
        shaded_under = Image.blend(under, Image.new("RGB", under.size, "black"), .64)
        # The first line of list panels starts below the seam.
        m = Image.new("L", (W, seam))
        dm=ImageDraw.Draw(m)
        for y in range(seam):
            dm.line((0,y,W,y), fill=int(255*(y+1)/seam))
        canvas.paste(shaded_under, (0,hh-seam), m)
    blurred = canvas.filter(ImageFilter.GaussianBlur(radius=15))
    return canvas, blurred


def _avatar(canvas, blob, bounds):
    x0, y0, x1, y1 = bounds
    s=x1-x0
    pic=None
    if blob:
        try:
            if len(blob) <= 2_500_000:
                with Image.open(BytesIO(blob)) as img:
                    if 0 < img.width*img.height <= 18_000_000:
                        pic=ImageOps.exif_transpose(img).convert("RGB")
        except (OSError, ValueError, TypeError):
            pic=None
    if pic is None:
        pic=Image.new("RGB", (s,s), (20,20,22))
        d=ImageDraw.Draw(pic)
        d.ellipse((int(s*.34),int(s*.19),int(s*.66),int(s*.50)),fill=(114,115,120))
        d.rounded_rectangle((int(s*.23),int(s*.55),int(s*.77),int(s*.92)), radius=int(s*.13),fill=(114,115,120))
    pic=ImageOps.fit(pic,(s,s),Image.Resampling.LANCZOS,centering=(.5,.40))
    mask=Image.new("L",(s,s),0)
    ImageDraw.Draw(mask).ellipse((0,0,s-1,s-1),fill=255)
    canvas.paste(pic,(x0,y0),mask)
    d=ImageDraw.Draw(canvas)
    d.ellipse((x0-2,y0-2,x1+2,y1+2),outline=(170,170,174),width=2)


def _fit(d, raw, max_width, pts=27, min_pts=17, style="semibold"):
    value = " ".join(str(raw or "").replace("\x00", "").split()) or "participante"
    for p in range(pts,min_pts-1,-1):
        f = _font(p,style)
        if d.textbbox((0,0),value,font=f)[2] <= max_width:
            return value,f
    f=_font(min_pts,style)
    while value and d.textbbox((0,0),value+"…",font=f)[2]>max_width:
        value=value[:-1]
    return value+"…",f


def _number(value):
    return f"{int(value):,}".replace(",", ".")


def generate_w_card(rows, avatars=None, group_name="grupo", banner=None):
    """Called by XPController with rows from existing XPDatabase.top().

    'banner' is intentionally ignored to avoid the legacy purple /wcover.
    The real group/user values are passed through, never supplied by this renderer.
    """
    base, blur = _base_layers()
    canvas=base.copy()
    avatars=avatars or {}
    for ix, rec in enumerate(list(rows)[:10]):
        y = 458 + ix*117
        x0,x1=68,1372
        y1=y+103
        region=(x0,y,x1,y1)
        # Blur ONLY behind glass panels; cover each region with charcoal tint.
        glass = blur.crop(region)
        _paste_rounded(canvas,glass,region,19)
        overlay=Image.new("RGBA", (x1-x0,103), (0,0,0,0))
        dg=ImageDraw.Draw(overlay)
        dg.rounded_rectangle((0,0,x1-x0-1,102),radius=19,
                             fill=(8,9,11,204),outline=(179,181,187,100),width=2)
        dg.line((20,2,x1-x0-20,2),fill=(242,242,246,20),width=1)
        glassout=Image.alpha_composite(canvas.crop(region).convert("RGBA"),overlay)
        canvas.paste(glassout.convert("RGB"),(x0,y))
        d=ImageDraw.Draw(canvas)

        if ix==0: plate=(71,51,25); metal=(237,208,143); outline=(162,123,66)
        elif ix==1: plate=(58,60,65);metal=(242,242,246);outline=(163,167,174)
        elif ix==2: plate=(68,43,32);metal=(237,197,164);outline=(160,109,83)
        else: plate=(29,30,34);metal=(235,236,238);outline=(98,101,106)
        d.rounded_rectangle((x0+9,y+7,x0+161,y1-7),radius=16,fill=plate,outline=outline,width=2)
        d.text((x0+85,y+51),"#"+str(ix+1),font=_font(38,"serif"),fill=metal,anchor="mm")
        user_id=rec.get("user_id")
        _avatar(canvas,avatars.get(user_id),(x0+184,y+17,x0+254,y+87))
        d=ImageDraw.Draw(canvas)
        display=rec.get("name") or "participante"
        name,f=_fit(d,display,400,28,17)
        d.text((x0+285,y+21),name,font=f,fill=(242,242,244))
        if rec.get("username"):
            handle="@"+str(rec["username"]).lstrip("@")
        else:
            handle="sem username"
        handle,f=_fit(d,handle,390,19,15,"sans")
        d.text((x0+287,y+60),handle,font=f,fill=(173,175,182))
        messages=max(0,int(rec.get("messages") or 0))
        xp=max(0,int(rec.get("xp") or 0))
        progress=calculate_progress(messages)
        level=int(progress["level"])
        ratio=max(0.,min(1.,float(progress.get("fill_ratio") or 0.)))
        d.rounded_rectangle((x0+700,y+29,x0+817,y+73),radius=22,
                            fill=(22,23,26),outline=outline,width=2)
        d.text((x0+758,y+51),f"Lv. {level}",font=_font(22,"semibold"),fill=(237,238,240),anchor="mm")
        d.text((x0+1015,y+22),_number(messages),font=_font(28,"semibold"),
               fill=(247,247,248),anchor="ra")
        d.text((x0+1015,y+65),_number(xp)+" XP",font=_font(17,"sans"),
               fill=(172,174,179),anchor="ra")
        bx0,bx1=x0+1042,x1-19
        by=y+44
        d.rounded_rectangle((bx0,by,bx1,by+16),radius=8,
                            fill=(37,38,42),outline=(121,123,128),width=1)
        n=int((bx1-bx0)*ratio)
        if n:
            d.rounded_rectangle((bx0,by,bx0+n,by+16),radius=min(8,max(1,n//2)),fill=metal)

    output=BytesIO()
    canvas.save(output,format="JPEG",quality=91,optimize=True,subsampling=0)
    LOG.info("%s | rows=%s | background=mandatory | render_source=%s",
             VERSION, min(len(rows),10),__file__)
    return output.getvalue()
