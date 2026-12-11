"""Purple gradient 3-person podium, ordered by accepted messages, not XP.

Draws from observed Telegram photos. If none is retrievable, visibly neutral
placeholder art is used; no unrelated portrait is ever substituted.
"""
from __future__ import annotations
from datetime import datetime, timezone
from io import BytesIO
from PIL import Image, ImageDraw, ImageFilter, ImageOps
from .visual_common import font, fit, portrait, jpeg_bytes

W, H = 1536, 990


def _background():
    canvas = Image.new('RGB', (W, H))
    d = ImageDraw.Draw(canvas)
    for y in range(H):
        t = y / H
        base = (int(15 + 23*t), int(8 + 9*t), int(36 + 37*t))
        d.line((0,y,W,y), fill=base)
    shine = Image.new('RGBA', (W,H), (0,0,0,0))
    s = ImageDraw.Draw(shine)
    s.ellipse((290,-470,1280,500), fill=(145,64,250,68))
    s.ellipse((1120,350,1820,1150), fill=(255,98,164,26))
    s.ellipse((-380,310,340,1190), fill=(137,101,239,31))
    return Image.alpha_composite(canvas.convert('RGBA'), shine.filter(ImageFilter.GaussianBlur(95)))


def _logo(base: Image.Image, raw: bytes | None):
    if not raw:
        return
    try:
        with Image.open(BytesIO(raw)) as src:
            if src.width * src.height > 16_000_000:
                return
            pic = ImageOps.contain(src.convert('RGBA'), (96,96), method=Image.Resampling.LANCZOS)
            base.alpha_composite(pic, ((W-pic.width)//2, 22))
    except (OSError, ValueError):
        pass


def _card(canvas: Image.Image, x: int, top: int, width: int, height: int,
          place: int, data: dict | None, photo: bytes | None):
    assert place in (1,2,3)
    # medal colors: gold, silver-white, copper/red
    theme = {1: ((246,186,65),(113,66,22)), 2: ((237,241,251),(83,85,112)),
             3: ((245,107,90),(115,46,56))}[place]
    rim, shade = theme
    layer = Image.new('RGBA', canvas.size, (0,0,0,0))
    d = ImageDraw.Draw(layer)
    d.rounded_rectangle((x+5,top+8,x+width-5,top+height+9),radius=52,fill=(*rim,31))
    d.rounded_rectangle((x,top,x+width,top+height),radius=54,fill=(*shade,214),outline=(*rim,245),width=4)
    d.rounded_rectangle((x+12,top+12,x+width-12,top+height-12),radius=43,outline=(*rim,85),width=2)
    d.rounded_rectangle((x+24,top+25,x+width-24,top+116),radius=28,fill=(*rim,235))
    # Soft vertical highlight behind the profile.
    canvas.alpha_composite(layer)
    draw=ImageDraw.Draw(canvas)
    label = f'#{place}'
    bb = draw.textbbox((0,0),label,font=font(78,True))
    draw.text((x+(width-(bb[2]-bb[0]))//2,top+23),label,font=font(78,True),fill=(30,22,49))
    avatar_size = min(width-105, 244 if place==1 else 190)
    ax = x + (width-avatar_size)//2
    ay = top+143
    frame = Image.new('RGBA', canvas.size, (0,0,0,0))
    fd = ImageDraw.Draw(frame)
    fd.rounded_rectangle((ax-8,ay-8,ax+avatar_size+8,ay+avatar_size+8),radius=42,
                         fill=(*rim,235),outline=(255,255,255,130),width=2)
    canvas.alpha_composite(frame)
    # Uses real user's Telegram photo or clean silhouette fallback.
    portrait(canvas, photo, (ax,ay,ax+avatar_size,ay+avatar_size),radius=35)
    d=ImageDraw.Draw(canvas)
    username = ('@'+str(data.get('username','')).lstrip('@')) if data and data.get('username') else (str(data['name']) if data else '—')
    username, face = fit(d,username,width-48,37,22,True)
    bb=d.textbbox((0,0),username,font=face)
    d.text((x+(width-(bb[2]-bb[0]))//2, ay+avatar_size+15),username,font=face,fill=(255,255,255))
    amount = f"{int(data.get('messages',0)):,}".replace(',', '.') if data else '0'
    value = f'{amount} messages'
    value, face = fit(d,value,width-30,35,22,True)
    bb=d.textbbox((0,0),value,font=face)
    d.text((x+(width-(bb[2]-bb[0]))//2, top+height-67),value,font=face,fill=(253,245,252))


def render_top3(rows: list[dict], avatars: dict[int,bytes | None] | None = None,
                logo: bytes | None = None, *, date: datetime | None = None) -> bytes:
    if len(rows)>3:
        rows = rows[:3]
    avatars = avatars or {}
    seen=set()
    for row in rows:
        if int(row['user_id']) in seen:
            raise ValueError('Duplicate member in top three')
        seen.add(int(row['user_id']))
    canvas=_background()
    _logo(canvas,logo)
    d=ImageDraw.Draw(canvas)
    title = 'Top 3 Chatters'
    bb=d.textbbox((0,0),title,font=font(78,True))
    d.text(((W-(bb[2]-bb[0]))//2,135),title,font=font(78,True),fill=(250,248,255))
    moment=date or datetime.now(timezone.utc)
    label=moment.strftime('%B %d, %Y')
    bb=d.textbbox((0,0),label,font=font(30))
    d.text(((W-(bb[2]-bb[0]))//2,240),label,font=font(30),fill=(205,194,228))
    d.rounded_rectangle((350,299,1186,303),radius=2,fill=(170,112,248))
    # #2, #1, #3. First appears higher and a little larger.
    for place, x, top, width, height in [(2,64,444,442,469),(1,528,360,480,553),(3,1030,444,442,469)]:
        data = rows[place-1] if len(rows)>=place else None
        photo = avatars.get(int(data['user_id'])) if data else None
        _card(canvas,x,top,width,height,place,data,photo)
    d=ImageDraw.Draw(canvas)
    d.text((65,950),'Ranking by verified group messages',font=font(19),fill=(169,155,196))
    return jpeg_bytes(canvas.convert('RGB'),quality=91)
