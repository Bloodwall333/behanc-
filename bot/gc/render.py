"""Faithful black/violet 16:9 Messages artwork; all statistics are dynamic.

The supplied design plate contributes decorative stars, nebula and light. Its
baked-in mockup cards are completely repainted to prevent fictitious data.
"""
from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

WIDTH, HEIGHT = 1536, 864
_RESAMPLE=Image.Resampling.LANCZOS
PLATE=Path(__file__).resolve().parent/'assets'/'scene.jpg'

_FONT_BOLD=(
    '/usr/share/fonts/truetype/inter/Inter-Bold.otf',
    '/usr/share/fonts/opentype/inter/Inter-Bold.otf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/truetype/lato/Lato-Bold.ttf',
    '/system/fonts/Roboto-Bold.ttf')
_FONT_REG=(
    '/usr/share/fonts/truetype/inter/Inter-Regular.otf',
    '/usr/share/fonts/opentype/inter/Inter-Regular.otf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/lato/Lato-Regular.ttf',
    '/system/fonts/Roboto-Regular.ttf')


def font(size, bold=False):
    for candidate in _FONT_BOLD if bold else _FONT_REG:
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate,int(size))
    return ImageFont.load_default(size=int(size))


def fit_font(draw, txt, width, size=52, minimum=20, bold=True):
    for step in range(int(size),int(minimum)-1,-1):
        f=font(step,bold)
        if draw.textbbox((0,0),txt,font=f)[2]<=width:
            return txt,f
    f=font(minimum,bold)
    while txt and draw.textbbox((0,0),txt+'…',font=f)[2]>width:
        txt=txt[:-1]
    return txt+'…',f


def rounded_gradient(img,rect,radius,top,bottom,edge=None):
    x0,y0,x1,y1=map(int,rect)
    w,h=x1-x0,y1-y0
    block=Image.new('RGBA',(w,h))
    db=ImageDraw.Draw(block)
    for y in range(h):
        a=y/max(1,h-1)
        col=tuple(round(top[i]*(1-a)+bottom[i]*a) for i in range(4))
        db.line((0,y,w,y),fill=col)
    mask=Image.new('L',(w,h))
    ImageDraw.Draw(mask).rounded_rectangle((0,0,w-1,h-1),radius=radius,fill=255)
    img.paste(block,(x0,y0),mask)
    if edge:
        ImageDraw.Draw(img).rounded_rectangle((x0+1,y0+1,x1-2,y1-2),radius=radius,outline=edge,width=2)


def glow(img, rect, radius, color, blur=26):
    layer=Image.new('RGBA',(WIDTH,HEIGHT))
    ImageDraw.Draw(layer).rounded_rectangle(rect,radius=radius,fill=color)
    img.alpha_composite(layer.filter(ImageFilter.GaussianBlur(blur)))


def avatar(blob, size, initials, *, ring=True):
    circular=Image.new('RGBA',(size,size),(0,0,0,0))
    circ=Image.new('L',(size,size))
    ImageDraw.Draw(circ).ellipse((0,0,size-1,size-1),fill=255)
    source=None
    if blob:
        try:
            with Image.open(BytesIO(blob)) as im:
                im=ImageOps.exif_transpose(im)
                if im.width*im.height>12_000_000:
                    raise ValueError('image too large')
                source=ImageOps.fit(im.convert('RGB'),(size,size),method=_RESAMPLE)
        except (Exception,Warning):
            source=None
    if source is None:
        source=Image.new('RGB',(size,size))
        d=ImageDraw.Draw(source)
        for y in range(size):
            t=y/max(1,size-1)
            d.line((0,y,size,y),fill=(int(61+25*t),int(27+20*t),int(119-29*t)))
        letters=''.join(x[:1] for x in str(initials).split()[:2]).upper() or 'G'
        ff=font(int(size*.30),True)
        d.text((size//2,size//2),letters,font=ff,anchor='mm',fill=(235,225,255))
    circular.paste(source,(0,0),circ)
    if ring:
        ImageDraw.Draw(circular).ellipse((1,1,size-2,size-2),outline=(189,145,255,185),width=2)
    return circular


def _format_number(n):
    return f'{max(0,int(n)):,}'


def _date(timestamp):
    if not timestamp:
        return 'Since tracking started'
    try:
        name=os.environ.get('GC_TIMEZONE','America/Bahia')
        z=ZoneInfo(name)
    except Exception:
        z=timezone.utc
    return 'Since '+datetime.fromtimestamp(int(timestamp),tz=z).strftime('%d/%m/%Y')


def _outer_plate():
    if PLATE.is_file():
        with Image.open(PLATE) as base:
            return base.convert('RGBA').resize((WIDTH,HEIGHT),_RESAMPLE)
    return Image.new('RGBA',(WIDTH,HEIGHT),(9,8,17,255))


def _secondary(name,count,rank,photo,upper=True):
    """Render the full secondary card on an independent blurred layer."""
    local=Image.new('RGBA',(WIDTH,HEIGHT))
    if upper:
        pos=(250,-40,1274,217); avx,avy=300,-12; namey=48
    else:
        pos=(265,629,1290,883); avx,avy=302,663; namey=685
    glow(local,(pos[0]+25,pos[1]+15,pos[2]-25,pos[3]-4),104,(111,47,211,65),36)
    rounded_gradient(local,pos,116,(18,15,27,255),(25,13,41,255),edge=(88,52,151,180))
    profile=avatar(photo,192,str(name),ring=True)
    local.alpha_composite(profile,(avx,avy))
    d=ImageDraw.Draw(local)
    text,tf=fit_font(d,str(name or 'member'),490,42,25)
    d.text((505,namey),text,font=tf,fill=(226,219,245),stroke_width=0)
    d.text((505,namey+61),f'#{rank}',font=font(37),fill=(172,160,212))
    num=_format_number(count)
    n,ff=fit_font(d,num,235,54,28)
    d.text((1221,namey+10),n,font=ff,anchor='ra',fill=(173,94,246))
    return local.filter(ImageFilter.GaussianBlur(7.0 if upper else 9.0))


def render_gc(group_name,total,first_at,top,group_photo=None,member_photos=()):
    """Returns a single high quality JPEG, fully dynamic text and avatars."""
    img=_outer_plate()
    # Completely cover stock mockup background cards before painting real data.
    # The decorative background outside these cards is kept from the plate.
    slate=Image.new('RGBA',(WIDTH,HEIGHT))
    rounded_gradient(slate,(245,-47,1284,224),116,(14,12,24,255),(19,12,32,255))
    rounded_gradient(slate,(260,623,1305,893),112,(16,11,29,255),(23,13,36,255))
    img.alpha_composite(slate)
    # Place real top chatters behind central card.
    for i in (0,1):
        entry=top[i] if i<len(top) else {}
        label=entry.get('username') or entry.get('name') or '—'
        if label!='—' and entry.get('username'):
            label='@'+label.lstrip('@')
        photo=member_photos[i] if i<len(member_photos) else None
        img.alpha_composite(_secondary(label,entry.get('messages',0),i+1,photo,upper=(i==0)))

    # Main soft body and highlights, floating in foreground as in approved reference.
    glow(img,(184,270,1353,605),104,(130,41,242,135),43)
    glow(img,(205,540,1320,621),83,(111,24,225,75),43)
    rounded_gradient(img,(174,255,1365,607),116,(22,21,29,255),(15,15,23,255),edge=(88,58,133,135))
    d=ImageDraw.Draw(img)
    # Top and bottom reflections inside card, clipped in a rounded mask.
    veil=Image.new('RGBA',(WIDTH,HEIGHT))
    dv=ImageDraw.Draw(veil)
    for y in range(255,324):
        opacity=int(130*(1-(y-255)/69)**2)
        dv.line((350,y,1275,y),fill=(139,48,232,opacity),width=1)
    for y in range(520,609):
        opacity=int(88*((y-520)/89)**2)
        dv.line((300,y,1280,y),fill=(110,17,218,opacity),width=1)
    imask=Image.new('L',(WIDTH,HEIGHT))
    ImageDraw.Draw(imask).rounded_rectangle((175,256,1363,606),116,fill=255)
    alpha=Image.composite(veil,Image.new('RGBA',(WIDTH,HEIGHT)),imask)
    img.alpha_composite(alpha.filter(ImageFilter.GaussianBlur(18)))
    # Main avatar is real Telegram photo; no fixed group-avatar content persists.
    img.alpha_composite(avatar(group_photo,224,group_name),(208,298))
    d=ImageDraw.Draw(img)
    # Left-side title automatically adapts to size. Count stays fixed right aligned.
    number=_format_number(total)
    n,ff=fit_font(d,number,280,71,38,True)
    d.text((1310,365),n,font=ff,anchor='ra',fill=(186,105,255),stroke_width=1,stroke_fill=(65,27,114))
    title=(str(group_name or 'group').strip() or 'group')
    x=475
    count_width=d.textbbox((0,0),number,font=ff)[2]
    # Reserve at least 32px between group name and number, even with wide numbers.
    max_title=max(230,1310-count_width-32-x)
    label,tf=fit_font(d,title,max_title,55,22,True)
    d.text((x,363),label,font=tf,fill=(233,236,250))
    d.text((x,437),_date(first_at),font=font(36),fill=(170,159,205))
    # Violet capsule is the only large foreground label, centred exactly as example.
    glow(img,(622,191,923,293),55,(164,68,252,100),24)
    rounded_gradient(img,(617,199,920,293),49,(185,96,255,255),(146,63,240,255))
    d=ImageDraw.Draw(img)
    d.text((768,246),'Messages',font=font(53),anchor='mm',fill=(255,255,255))
    # JPEG <= Telegram image payload limit; no disk files or leaked temp images.
    out=BytesIO()
    img.convert('RGB').save(out,format='JPEG',quality=92,optimize=True,subsampling=0)
    return out.getvalue()
