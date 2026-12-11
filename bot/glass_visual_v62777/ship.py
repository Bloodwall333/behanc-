"""Premium, data-driven /ship compositor for Media Guard (v6.27.78).

Only the scene geometry is static. Telegram photos, participant labels, existing
compatibility score and configured footer are composed for each invocation.
Pillow only; no screenshot/reference image is used as a template. The static
scene may be pregenerated from this source to lower CPU on Android/PRoot.
"""
from __future__ import annotations

from functools import lru_cache
from io import BytesIO
from pathlib import Path
import math
import random

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps
from .core import font, clean, fitting, save

WIDTH, HEIGHT = 1672, 941
SIZE = (WIDTH, HEIGHT)
SCENE_FILE = Path(__file__).with_name('ship_scene_v62778.webp')
LEFT_BOX = (190, 297, 480, 575)
RIGHT_BOX = (1182, 297, 1472, 575)
LEFT_CAPSULE = (189, 592, 480, 659)
RIGHT_CAPSULE = (1182, 592, 1473, 659)
SCORE_CENTER = (834, 472)


def _mix(a, b, t):
    return int(a + (b - a) * min(1, max(0, t)))


def _rr_mask(sz, r, factor=3):
    w, h = sz
    layer = Image.new('L', (w * factor, h * factor), 0)
    ImageDraw.Draw(layer).rounded_rectangle((0, 0, w * factor - 1, h * factor - 1), radius=int(r * factor), fill=255)
    return layer.resize(sz, Image.Resampling.LANCZOS)


def _heart_points(cx, cy, scale, count=720):
    points = []
    for i in range(count):
        t = 2 * math.pi * i / count
        x = 16 * math.sin(t) ** 3
        y = 13 * math.cos(t) - 5 * math.cos(2*t) - 2 * math.cos(3*t) - math.cos(4*t)
        points.append((round(cx + x * scale), round(cy - y * scale)))
    return points


def _heart_mask(size, center, scale, factor=2):
    w, h = size
    mask = Image.new('L', (w*factor, h*factor), 0)
    vertices = _heart_points(center[0]*factor, center[1]*factor, scale*factor)
    ImageDraw.Draw(mask).polygon(vertices, fill=255)
    return mask.resize(size, Image.Resampling.LANCZOS)


def _glow(im, bbox, color, sigma, strength=140, rounded=None):
    # Small source layer blurred in its own region to avoid huge per-layer copies.
    x0, y0, x1, y1 = [int(v) for v in bbox]
    pad = max(12, int(sigma * 3))
    clip = (max(0, x0-pad), max(0, y0-pad), min(WIDTH, x1+pad), min(HEIGHT, y1+pad))
    w, h = clip[2]-clip[0], clip[3]-clip[1]
    if w < 2 or h < 2:
        return
    layer = Image.new('RGBA', (w, h))
    d = ImageDraw.Draw(layer)
    rel = (x0-clip[0], y0-clip[1], x1-clip[0], y1-clip[1])
    if rounded is None:
        d.ellipse(rel, fill=(*color, strength))
    else:
        d.rounded_rectangle(rel, radius=rounded, fill=(*color, strength))
    im.alpha_composite(layer.filter(ImageFilter.GaussianBlur(sigma)), clip[:2])


def _backdrop():
    im = Image.new('RGBA', SIZE)
    d = ImageDraw.Draw(im)
    # All colors and bokeh are procedural, never derived from a finished reference.
    for y in range(HEIGHT):
        k = y / HEIGHT
        if k < .70:
            t = k / .70
            color = (_mix(16, 23, t), _mix(5, 9, t), _mix(16, 24, t), 255)
        else:
            t = (k-.70)/.30
            color = (_mix(23, 11, t), _mix(9, 4, t), _mix(24, 14, t), 255)
        d.line((0,y,WIDTH,y),fill=color)
    _glow(im, (-250,-90,520,580), (218,24,114), 125, 110)
    _glow(im, (1190,-220,1830,440), (235,43,120), 135, 115)
    _glow(im, (500,80,1260,800), (107,21,71), 160, 87)
    _glow(im, (80,540,650,1000), (222,29,102), 105, 64)
    _glow(im, (1010,530,1610,1040), (249,42,118), 115, 78)
    rng = random.Random(62778)
    bokeh = Image.new('RGBA', SIZE)
    bd = ImageDraw.Draw(bokeh, 'RGBA')
    for j in range(36):
        x = rng.randint(-40, WIDTH+40)
        y = rng.randint(-140, 820)
        r = rng.randint(9,46)
        alpha = rng.randint(35, 110)
        bd.ellipse((x-r,y-r,x+r,y+r), fill=(255,51+rng.randint(20,95),145+rng.randint(0,80),alpha))
    for x,y,r in ((85,324,29),(152,53,21),(1490,54,39),(1594,139,28),(1196,31,21),(1325,238,20)):
        bd.polygon(_heart_points(x,y,r/14,120), fill=(255,80,165,125))
    im.alpha_composite(bokeh.filter(ImageFilter.GaussianBlur(20)))
    # Soft ground reflections and a subtle polished-floor horizon.
    horizon = Image.new('RGBA', SIZE)
    hd = ImageDraw.Draw(horizon,'RGBA')
    hd.line((0,828,WIDTH,828), fill=(255,110,175,67),width=2)
    for x,w in ((130,220),(570,260),(1120,280),(1460,160)):
        hd.ellipse((x-w,832,x+w,1030), fill=(245,50,127,82))
        hd.line((x-w//2,844,x+w//2,844),fill=(255,191,216,50),width=2)
    im.alpha_composite(horizon.filter(ImageFilter.GaussianBlur(25)))
    return im


def _glass_panel(im):
    rect=(110,84,1562,818)
    w,h=rect[2]-rect[0],rect[3]-rect[1]
    mask=_rr_mask((w,h),84)
    # Gaussian blur of the content *behind* the glass, clipped to its silhouette.
    behind=im.crop(rect).filter(ImageFilter.GaussianBlur(34))
    im.paste(behind,rect[:2],mask)
    veil=Image.new('RGBA',(w,h),(10,7,14,207))
    shade=Image.new('RGBA',(w,h));sd=ImageDraw.Draw(shade,'RGBA')
    for y in range(h):
        a = int(28 + 34*max(0,(y/h-.38)))
        sd.line((0,y,w,y),fill=(42,18,36,a))
    veil.alpha_composite(shade)
    veil.putalpha(ImageChops.multiply(veil.getchannel('A'),mask))
    im.alpha_composite(veil,rect[:2])
    _glow(im,rect,(255,115,175),21,70,rounded=84)
    rim=Image.new('RGBA',SIZE)
    rd=ImageDraw.Draw(rim,'RGBA')
    rd.rounded_rectangle(rect,radius=84,outline=(255,186,212,150),width=3)
    rd.rounded_rectangle((115,89,1557,813),radius=80,outline=(255,231,242,51),width=2)
    rim_blur=rim.filter(ImageFilter.GaussianBlur(10))
    im.alpha_composite(rim_blur)
    im.alpha_composite(rim)
    d=ImageDraw.Draw(im,'RGBA')
    # Specular arcs, gentle top-edge gleam, and bright rim fragments.
    # Short local glints: an ellipse the size of the entire card would cross its contents.
    d.arc((111,85,285,259),185,263,fill=(255,251,255,180),width=5)
    d.arc((1388,85,1562,259),273,353,fill=(255,220,240,153),width=4)
    d.arc((1388,643,1562,818),6,87,fill=(255,199,226,138),width=3)
    d.line((282,90,1198,90),fill=(255,223,238,103),width=2)
    _glow(im,(136,98,420,111),(255,232,246),19,200,rounded=8)
    _glow(im,(1279,110,1510,127),(255,139,183),31,170,rounded=6)


def _pill(im, box, r=32, color=(25,12,23,172), edge=(255,190,216,150), glow=57):
    x0,y0,x1,y1=box;w,h=x1-x0,y1-y0
    if glow:_glow(im,box,(255,70,151),16,glow,rounded=r)
    mask=_rr_mask((w,h),r)
    under=im.crop(box).filter(ImageFilter.GaussianBlur(18))
    im.paste(under,(x0,y0),mask)
    overlay=Image.new('RGBA',(w,h),color)
    overlay.putalpha(ImageChops.multiply(overlay.getchannel('A'),mask))
    im.alpha_composite(overlay,(x0,y0))
    d=ImageDraw.Draw(im,'RGBA')
    d.rounded_rectangle((x0,y0,x1-1,y1-1),radius=r,outline=edge,width=2)
    d.line((x0+r+8,y0+3,x1-r-8,y0+3),fill=(255,241,249,94),width=2)


def _panels(im):
    for box in (LEFT_BOX,RIGHT_BOX):
        x0,y0,x1,y1=box
        _glow(im,(x0-7,y0-8,x1+7,y1+8),(255,39,133),18,101,rounded=43)
        # Empty dark recessed pane awaiting current Telegram profile photo.
        mask=_rr_mask((x1-x0,y1-y0),36)
        im.paste(Image.new('RGB',(x1-x0,y1-y0),(22,16,27)),(x0,y0),mask)
    for box in (LEFT_CAPSULE,RIGHT_CAPSULE):
        _pill(im,box,31,color=(30,17,30,179),edge=(255,160,208,137),glow=46)


def _header_and_footer(im):
    _pill(im,(189,149,294,249),24,(64,19,47,180),(255,207,229,187),74)
    # A proper vector heart in the icon, not a font emoji.
    head=_heart_points(241,199,1.30,250)
    glow=Image.new('RGBA',SIZE)
    ImageDraw.Draw(glow).polygon(head,fill=(255,58,143,232))
    im.alpha_composite(glow.filter(ImageFilter.GaussianBlur(12)))
    ImageDraw.Draw(im).polygon(head,fill=(255,132,187,255))
    _pill(im,(667,715,998,785),35,(37,13,32,180),(255,196,221,156),73)
    # Telegram plane, drawn with polygons, not an external logo asset.
    d=ImageDraw.Draw(im,'RGBA')
    d.polygon([(704,751),(745,733),(727,767),(724,751)],fill=(255,252,255,242))
    d.line((724,751,741,736),fill=(89,35,68,240),width=2)


def _heart(im):
    ox,oy=575,248;ww,hh=522,483
    local=_heart_mask((ww,hh),(834-ox,456-oy),14.45,3)
    # Multi-scale pink corona behind the mathematical heart silhouette.
    glow=Image.new('RGBA',(ww,hh),(255,25,135,0))
    for sigma,opacity in ((31,173),(15,190),(5,128)):
        glow.putalpha(local.filter(ImageFilter.GaussianBlur(sigma)).point(lambda v,opacity=opacity: v*opacity//255))
        im.alpha_composite(glow,(ox,oy))
    # Recessed darker lower body and deep-magenta glass gradient.
    face=Image.new('RGBA',(ww,hh))
    fd=ImageDraw.Draw(face)
    for y in range(hh):
        t=y/max(1,hh-1)
        if t<.5:
            s=t*2; col=(_mix(255,248,s),_mix(187,55,s),_mix(219,148,s))
        else:
            s=(t-.5)*2;col=(_mix(248,234,s),_mix(55,21,s),_mix(148,113,s))
        fd.line((0,y,ww,y),fill=(*col,255))
    face.putalpha(local)
    # Large softly focused highlights are clipped to the heart mask.
    shine=Image.new('RGBA',(ww,hh))
    sd=ImageDraw.Draw(shine)
    sd.ellipse((20,-35,285,202),fill=(255,250,255,142))
    sd.ellipse((250,-10,495,206),fill=(255,238,251,106))
    sd.ellipse((85,225,438,490),fill=(175,0,86,92))
    sd.ellipse((15,90,200,440),fill=(85,0,68,72))
    sd.ellipse((375,95,540,430),fill=(103,0,79,64))
    shine=shine.filter(ImageFilter.GaussianBlur(42))
    shine.putalpha(ImageChops.multiply(shine.getchannel('A'),local))
    face.alpha_composite(shine)
    # Edge-light and a narrow silver-pink internal rim.
    dilated=local.filter(ImageFilter.MaxFilter(11))
    inner=ImageChops.subtract(local,local.filter(ImageFilter.MinFilter(7)))
    outer=ImageChops.subtract(dilated,local)
    stroke=Image.new('RGBA',(ww,hh),(255,233,247,0))
    stroke.putalpha(inner.point(lambda v:v*176//255))
    face.alpha_composite(stroke)
    outerline=Image.new('RGBA',(ww,hh),(255,79,168,0))
    outerline.putalpha(outer.point(lambda v:v*126//255))
    face.alpha_composite(outerline)
    # Curved specular streaks follow the two upper lobes, without emoji glyphs.
    spec=Image.new('RGBA',(ww,hh))
    sd=ImageDraw.Draw(spec,'RGBA')
    # Polished-glass specular highlights: slender curved ribbons, not circular dots.
    sd.polygon([(52,120),(62,82),(84,56),(121,42),(144,43),(134,52),
                (105,61),(79,88),(64,118)],fill=(255,255,255,202))
    sd.polygon([(288,70),(315,47),(349,38),(392,45),(411,61),
                (392,57),(359,48),(324,61),(300,86)],fill=(255,255,255,170))
    sd.ellipse((74,120,85,131),fill=(255,255,255,218))
    spec=spec.filter(ImageFilter.GaussianBlur(3))
    spec.putalpha(ImageChops.multiply(spec.getchannel('A'),local))
    face.alpha_composite(spec)
    im.alpha_composite(face,(ox,oy))
    # Crest highlight near lower heart tip and slight reflected splash.
    _glow(im,(809,694,857,713),(255,211,238),15,178)
    _pill(im,(680,425,988,527),48,(255,58,148,130),(255,229,247,200),111)
    d=ImageDraw.Draw(im,'RGBA')
    d.line((745,429,914,429),fill=(255,248,255,113),width=2)


def construct_static_scene():
    """Generate the reusable scene procedurally, with no identities or score."""
    scene=_backdrop()
    _glass_panel(scene)
    _panels(scene)
    _header_and_footer(scene)
    _heart(scene)
    return scene


@lru_cache(maxsize=1)
def _static_scene():
    # Precompiled image is optional. It was generated by construct_static_scene()
    # and deliberately contains NO text, photos, scores or Telegram data.
    if SCENE_FILE.is_file():
        try:
            with Image.open(SCENE_FILE) as stored:
                if stored.size==SIZE:return stored.convert('RGBA')
        except (OSError,ValueError):
            pass
    return construct_static_scene()


def _photo(im, raw, box):
    x0,y0,x1,y1=box
    w,h=x1-x0,y1-y0
    candidate=None
    if isinstance(raw,(bytes,bytearray,memoryview)) and 0<len(raw)<=4_000_000:
        try:
            with Image.open(BytesIO(raw)) as src:
                if src.width*src.height>18_000_000:raise ValueError('oversized image')
                oriented=ImageOps.exif_transpose(src)
                candidate=ImageOps.fit(oriented.convert('RGB'),(w,h),Image.Resampling.LANCZOS,centering=(.5,.40)).convert('RGBA')
        except (OSError,ValueError,Image.DecompressionBombError):
            candidate=None
    if candidate is None:
        candidate=Image.new('RGBA',(w,h))
        cd=ImageDraw.Draw(candidate)
        for y in range(h):
            t=y/h
            cd.line((0,y,w,y),fill=(_mix(49,15,t),_mix(35,13,t),_mix(57,26,t),255))
        # Soft silver avatar in a recessed, realistic placeholder.
        cd.ellipse((104,54,186,146),fill=(218,221,233,250))
        cd.rounded_rectangle((63,164,227,305),radius=78,fill=(210,212,225,248))
    mask=_rr_mask((w,h),36)
    im.paste(candidate,(x0,y0),mask)
    d=ImageDraw.Draw(im,'RGBA')
    # The outer photographic rim is added after the photo to integrate its edge.
    d.rounded_rectangle((x0-3,y0-3,x1+2,y1+2),radius=39,outline=(255,88,162,200),width=4)
    d.rounded_rectangle((x0+2,y0+2,x1-3,y1-3),radius=34,outline=(255,235,247,110),width=2)
    d.arc((x0-4,y0-4,x0+80,y0+80),180,270,fill=(255,250,255,190),width=4)
    d.arc((x1-84,y0-4,x1+4,y0+84),271,359,fill=(255,222,237,177),width=3)
    d.line((x0+67,y0-2,x1-67,y0-2),fill=(255,245,252,95),width=2)


def _text_center(im,text,box,size,minimum,bold=True,colour=(254,251,255,255),pad=15):
    text=clean(text,default='member',limit=140)
    x0,y0,x1,y1=box
    d=ImageDraw.Draw(im)
    value,face=fitting(d,text,x1-x0-pad*2,size,minimum,bold)
    d.text(((x0+x1)//2,(y0+y1)//2),value,font=face,fill=colour,anchor='mm')
    return value


def _pct(value):
    if value is None:raise ValueError('compatibility score missing; cannot fabricate a result')
    try:score=int(value)
    except (ValueError,TypeError,OverflowError) as exc:
        raise ValueError('compatibility score is not an integer') from exc
    if score<0 or score>100:raise ValueError('compatibility score outside 0..100')
    return score


def render_ship(left, right, avatar_left=None, avatar_right=None,
                percent=None, bot_icon=None, brand_handle='ville'):
    """Preserves original v77 signature consumed by ultraviolet.runtime.ship_command.

    Rendering is synchronous by design: the existing handler executes it in
    asyncio.to_thread under its semaphore, avoiding event loop blocking.
    """
    score=_pct(percent)
    # A fresh copy prevents concurrent requests from sharing mutable canvas.
    im=_static_scene().copy()
    _photo(im,avatar_left,LEFT_BOX)
    _photo(im,avatar_right,RIGHT_BOX)
    _text_center(im,left,LEFT_CAPSULE,28,15,True)
    _text_center(im,right,RIGHT_CAPSULE,28,15,True)
    title=ImageDraw.Draw(im,'RGBA')
    title.text((315,146),'/ship',font=font(69,True),fill=(255,252,255,255))
    title.text((318,227),'User compatibility analysis',font=font(27),fill=(219,209,222,255))
    # Slight dark embossing gives the score typographic depth against glass.
    score_box=(689,435,980,516)
    _text_center(im,f'{score}%',score_box,79,50,True)
    sign=clean(brand_handle,default='ville',limit=50)
    _text_center(im,sign,(755,724,976,775),31,16,True)
    return save(im,quality=94)
