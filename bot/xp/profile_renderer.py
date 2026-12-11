"""Pillow-based 1536x562 level card with measured text layout and real optional avatar."""
from __future__ import annotations
import io
from functools import lru_cache
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter
from .xp_engine import calculate_progress

W, H = 1536, 562
FONT_CHOICES = [
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf',
    '/usr/share/fonts/opentype/inter/Inter-Regular.otf',
]
BOLD_CHOICES = [
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf',
    '/usr/share/fonts/opentype/inter/Inter-Bold.otf',
]


@lru_cache(maxsize=64)
def font(size, bold=False):
    for path in (BOLD_CHOICES if bold else FONT_CHOICES):
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)


def fit(draw, text, max_width, size=46, minimum=22, bold=True):
    text = str(text or 'participant').replace('\n',' ').strip()
    for sz in range(size, minimum-1, -1):
        face = font(sz,bold)
        if draw.textbbox((0,0),text,font=face)[2] <= max_width:
            return text,face
    face=font(minimum,bold)
    while len(text)>2 and draw.textbbox((0,0),text+'…',font=face)[2]>max_width:
        text=text[:-1]
    return text+'…',face


def background(width,height):
    # Linear 2D gradient composed in C by Pillow; no per-pixel Python loops.
    top = Image.new('RGB', (width, height))
    draw = ImageDraw.Draw(top)
    for y in range(height):
        mix = y / max(1, height)
        base = (int(8 + 8 * mix * .55),
                int(36 + 18 * mix * .55),
                int(102 + 46 * mix * .55))
        draw.line((0, y, width, y), fill=base)
    # Preserve a restrained diagonal illumination along X.
    overlay = Image.new('RGB', (width, 1))
    odraw = ImageDraw.Draw(overlay)
    for x in range(width):
        f = x / max(1, width)
        odraw.point((x, 0), fill=(int(8+8*f*.45), int(36+18*f*.45), int(102+46*f*.45)))
    overlay = overlay.resize((width, height))
    # A subtle vertical + horizontal variation, computed in Pillow's native core.
    from PIL import ImageChops
    offsets = Image.new('RGB', (width, height), (8, 36, 102))
    composite = ImageChops.add(ImageChops.subtract(top, offsets), ImageChops.subtract(overlay, offsets))
    return ImageChops.add(composite, offsets)


def draw_grid(canvas,spacing=52):
    lay=Image.new('RGBA',canvas.size,(0,0,0,0));d=ImageDraw.Draw(lay)
    for x in range(0,canvas.width,spacing):
        d.line((x,0,x,canvas.height),fill=(176,220,255,16),width=1)
    for y in range(0,canvas.height,spacing):
        d.line((0,y,canvas.width,y),fill=(176,220,255,16),width=1)
    canvas.paste(Image.alpha_composite(canvas.convert('RGBA'),lay).convert('RGB'))


def avatar_image(raw, size):
    if raw:
        try:
            pic=Image.open(io.BytesIO(raw)).convert('RGB')
            return ImageOps.fit(pic,size,method=Image.Resampling.LANCZOS,centering=(.5,.42))
        except (OSError,ValueError):
            pass
    pict=Image.new('RGB',size,(28,65,136));p=ImageDraw.Draw(pict)
    cx,cy=size[0]//2,size[1]//2
    p.ellipse((cx-70,cy-123,cx+70,cy+17),fill=(99,159,215))
    p.rounded_rectangle((cx-126,cy+36,cx+126,cy+210),radius=78,fill=(99,159,215))
    return pict


def card_bytes(name,username,messages,global_messages,rank,avatar=None,*,level_up=True):
    metrics=calculate_progress(messages)
    image=background(W,H)
    d=ImageDraw.Draw(image)
    # Transparent grid on indigo background; avatar has strong thick white frame.
    for x in range(0,W,54):d.line((x,0,x,H),fill=(44,76,143),width=1)
    for y in range(0,H,54):d.line((0,y,W,y),fill=(44,76,143),width=1)
    content_right=1130
    name,face=fit(d,name,960,55,26)
    bbox=d.textbbox((0,0),name,font=face)
    d.text(((content_right-65-(bbox[2]-bbox[0]))/2,48),name,font=face,fill='white')
    user='@'+username.lstrip('@') if username else 'member'
    nick,nickfont=fit(d,user,850,29,18,False)
    tw=d.textbbox((0,0),nick,font=nickfont)[2]
    d.text(((content_right-65-tw)/2,120),nick,font=nickfont,fill=(175,205,246))
    if level_up:
        d.rounded_rectangle((45,168,218,202),radius=12,fill=(25,102,190),outline=(86,170,249),width=2)
        d.text((61,174),'level up',fill='white',font=font(20,True))
    d.rounded_rectangle((46,234,1008,308),radius=29,fill=(6,29,82),outline=(70,122,211),width=2)
    fill=int(958*metrics['fill_ratio'])
    if fill:
        d.rounded_rectangle((49,237,49+max(3,fill),305),radius=min(27,max(2,fill//2)),fill=(80,191,251))
    exp=f"{metrics['xp']:,} / {metrics['xp_next']:,} xp"
    d.text((75,256),exp,font=font(27,True),fill=(245,250,255),stroke_width=1,stroke_fill=(9,37,101))
    d.rounded_rectangle((1025,233,1117,310),radius=24,fill=(39,125,223),outline=(171,226,255),width=3)
    lvl=str(metrics['level']);bb=d.textbbox((0,0),lvl,font=font(35,True))
    d.text((1071-(bb[2]-bb[0])/2,251),lvl,font=font(35,True),fill='white')
    panels=[('global message count',global_messages),('chat message count',messages),('rank',f'#{rank}' if rank else '—')]
    for ix,(label,value) in enumerate(panels):
        x=46+ix*360
        d.rounded_rectangle((x,369,x+339,492),radius=23,fill=(21,61,131),outline=(89,139,218),width=2)
        label,labfont=fit(d,label,302,21,15,False)
        d.text((x+22,386),label,font=labfont,fill=(167,208,253))
        d.text((x+22,425),f'{value:,}' if isinstance(value,int) else str(value),font=font(38,True),fill='white')
    d.text((47,519),f"next level: {metrics['xp_remaining']} xp • {metrics['percent']:.1f}% completed",font=font(18),fill=(170,206,246))
    # Large framed real avatar at right.
    x0,y0,x1,y1=1160,34,1503,526
    d.rounded_rectangle((x0-7,y0-7,x1+7,y1+7),radius=51,fill=(245,252,255))
    size=(x1-x0,y1-y0)
    raw=avatar_image(avatar,size)
    mask=Image.new('L',size,0)
    ImageDraw.Draw(mask).rounded_rectangle((0,0,size[0],size[1]),radius=43,fill=255)
    image.paste(raw,(x0,y0),mask)
    out=io.BytesIO()
    image.save(out,format='JPEG',quality=91,optimize=True,subsampling=0)
    return out.getvalue()


def generate_level_card(stats, avatar=None):
    return card_bytes(stats['name'],stats.get('username'),stats['messages'],
                      stats['global_messages'],stats.get('rank'),avatar)
