# MG42_INTEGRITY
"""Media Guard /actv V2 · reference-size 1536x819, fully dynamic Pillow scene.

This module performs no network access and no database writes. Render off the event loop.
"""
from __future__ import annotations
from functools import lru_cache
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps
import io
import math

W, H = 1536, 819
WHITE = (242, 246, 255, 255)


def metrics(messages: int, goal: int = 100):
    """(progress percent, remaining, cycle number, cycle messages) with exact multiples at 100%."""
    today = max(0, int(messages))
    goal = max(1, int(goal))
    if today == 0:
        return 0.0, goal, 1, 0
    cycle = (today - 1) // goal + 1
    within = (today - 1) % goal + 1
    return 100.0 * within / goal, goal - within, cycle, within


@lru_cache(maxsize=90)
def font(size, bold=False):
    names = (('DejaVuSans-Bold.ttf', '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'),
             ('DejaVuSans.ttf', '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'))
    for path in (names[0] if bold else names[1]):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def clean(value, max_len=120):
    return ''.join(ch for ch in str(value) if ch.isprintable() and ch not in '\r\n\t')[:max_len].strip()


def fitted(draw, string, max_width, high, low=17, bold=True):
    s = clean(string) or 'Unknown'
    for size in range(high, low-1, -1):
        f=font(size,bold)
        if draw.textbbox((0,0),s,font=f)[2] <= max_width:
            return s,f
    f=font(low,bold)
    while s and draw.textbbox((0,0),s+'…',font=f)[2]>max_width:
        s=s[:-1]
    return s+'…',f


@lru_cache(maxsize=1)
def background():
    im=Image.new('RGBA',(W,H))
    d=ImageDraw.Draw(im,'RGBA')
    for y in range(H):
        t=y/H
        d.line((0,y,W,y),fill=(int(7+4*t),int(7+8*t),int(13+35*t),255))
    spots=Image.new('RGBA',(W,H))
    s=ImageDraw.Draw(spots,'RGBA')
    s.ellipse((-500,530,930,1670), fill=(14,55,251,235))
    s.ellipse((770,505,1930,1530), fill=(34,39,236,220))
    s.ellipse((275,725,1210,1290), fill=(34,61,239,230))
    im.alpha_composite(spots.filter(ImageFilter.GaussianBlur(145)))
    d=ImageDraw.Draw(im,'RGBA')
    for x,y,r in ((229,125,22),(742,27,19),(1230,71,24),(451,409,16),
                  (96,585,17),(1235,576,18),(216,777,22),(855,728,14)):
        c=(112,128,211,48)
        d.polygon([(x,y-r),(x+r//4,y-r//4),(x+r,y),(x+r//4,y+r//4),
                   (x,y+r),(x-r//4,y+r//4),(x-r,y),(x-r//4,y-r//4)],fill=c)
    return im


def glass(base,xy,r=35,tint=(35,46,90,170),stroke=(104,134,214,125)):
    x0,y0,x1,y1=map(int,xy)
    width,height=x1-x0,y1-y0
    if width<=1 or height<=1: return
    under=base.crop((x0,y0,x1,y1)).filter(ImageFilter.GaussianBlur(19))
    mask=Image.new('L',(width,height))
    ImageDraw.Draw(mask).rounded_rectangle((1,1,width-2,height-2),radius=r,fill=255)
    layer=Image.new('RGBA',(width,height))
    layer.paste(under,(0,0),mask)
    glaze=Image.new('RGBA',(width,height))
    g=ImageDraw.Draw(glaze,'RGBA')
    g.rounded_rectangle((1,1,width-2,height-2),radius=r,fill=tint,outline=stroke,width=2)
    g.line((r+5,3,width-r-5,3), fill=(209,223,255,53),width=2)
    layer.alpha_composite(glaze)
    base.alpha_composite(layer,(x0,y0))


def paste_avatar(base,raw,center,r,label,ring=(124,147,243,255)):
    x,y=center
    mask=Image.new('L',(2*r,2*r),0)
    ImageDraw.Draw(mask).ellipse((0,0,2*r-1,2*r-1),fill=255)
    ok=False
    if raw and len(raw)<=2_500_000:
        try:
            with Image.open(io.BytesIO(raw)) as image:
                if image.width*image.height>12_000_000: raise ValueError('too many pixels')
                img=ImageOps.fit(ImageOps.exif_transpose(image).convert('RGBA'),(2*r,2*r),method=Image.Resampling.LANCZOS)
            base.paste(img,(x-r,y-r),mask)
            ok=True
        except (OSError,ValueError):pass
    if not ok:
        d=ImageDraw.Draw(base,'RGBA')
        d.ellipse((x-r,y-r,x+r,y+r),fill=(26,37,76,248))
        initials=''.join(part[:1] for part in clean(label,50).split()[:2]).upper() or '•'
        d.text((x,y),initials,font=font(max(14,int(r*.7)),True),anchor='mm',fill=WHITE)
    ImageDraw.Draw(base,'RGBA').ellipse((x-r-2,y-r-2,x+r+2,y+r+2),outline=ring,width=2)


def draw_scene(*,group_name,total_today,target_name,username=None,avatar=None,
               requester_name='',requester_avatar=None,logo=None,group_avatar=None,goal=100):
    """Complete indicates message-goal completion, not Telegram online activity."""
    today=max(0,int(total_today));goal=max(1,int(goal))
    percent,remaining,cycle,_=metrics(today,goal)
    base=background().copy()
    d=ImageDraw.Draw(base,'RGBA')
    # available = operation of the graphic module, never user online presence
    glass(base,(52,53,257,111),29,(9,72,53,192),(45,166,112,120))
    d=ImageDraw.Draw(base,'RGBA')
    d.ellipse((77,76,95,94),fill=(73,249,174,255))
    d.text((107,82),'Tracking',font=font(24),fill=(111,254,198,255),anchor='lm')
    title,tf=fitted(d,group_name,760,57,24,True)
    d.text((777,110),title,font=tf,fill=WHITE,anchor='mm')
    # left floating group symbol: genuine photo, not a hardcoded logo
    source=group_avatar or logo
    cx0,cy0=280,425
    glow=Image.new('RGBA',(W,H))
    ImageDraw.Draw(glow,'RGBA').ellipse((cx0-112,cy0-112,cx0+112,cy0+112),fill=(75,86,232,104))
    base.alpha_composite(glow.filter(ImageFilter.GaussianBlur(51)))
    if source:
        paste_avatar(base,source,(cx0,cy0),109,group_name,ring=(175,186,255,120))
    else:
        # neutral fallback: initials indicate absent Telegram group photo
        paste_avatar(base,None,(cx0,cy0),95,group_name,ring=(107,131,190,90))
    # Center gauge and light scattering
    cx,cy=771,383
    halo=Image.new('RGBA',(W,H))
    gd=ImageDraw.Draw(halo,'RGBA')
    gd.ellipse((cx-228,cy-228,cx+228,cy+228),outline=(67,100,214,125),width=18)
    base.alpha_composite(halo.filter(ImageFilter.GaussianBlur(31)))
    d=ImageDraw.Draw(base,'RGBA')
    d.ellipse((cx-250,cy-250,cx+250,cy+250),fill=(20,21,34,128),outline=(67,71,104,90),width=16)
    d.ellipse((cx-222,cy-222,cx+222,cy+222),fill=(12,12,23,231),outline=(45,48,72,188),width=16)
    d.arc((cx-204,cy-204,cx+204,cy+204),-90,269,fill=(31,37,66,230),width=25)
    if percent>0:
        d.arc((cx-204,cy-204,cx+204,cy+204),-90,-90+3.59*percent,fill=(118,153,252,251),width=24)
    d.text((cx,cy-7),f'{percent:.0f}%',font=font(108,True),fill=WHITE,anchor='mm')
    d.text((cx,cy+92),'Current cycle',font=font(32),fill=(166,171,230,255),anchor='mm')
    d.text((cx,cy+132),f'Cycle {cycle} · {metrics(today,goal)[3]}/{goal}',font=font(17),fill=(150,161,205,245),anchor='mm')
    d.text((cx,cy+158),f'{today:,} today · {today//goal} cycles completed',font=font(16),fill=(121,131,189,245),anchor='mm')
    # Right large counter, matching reference's typography and spacing
    d=ImageDraw.Draw(base,'RGBA')
    amount,af=fitted(d,f'{remaining:,}',344,154,69,True)
    d.text((1260,392),amount,font=af,fill=WHITE,anchor='mm')
    d.text((1260,525),'To next cycle',font=font(36),fill=(126,125,236,255),anchor='mm')
    # Selected member card anchored on central ring
    glass(base,(585,578,966,716),65,(24,32,74,206),(81,106,177,170))
    paste_avatar(base,avatar,(645,649),48,target_name)
    d=ImageDraw.Draw(base,'RGBA')
    who,wf=fitted(d,target_name,237,34,17,True)
    d.text((719,642),who,font=wf,fill=WHITE,anchor='lm')
    if username:
        handle,hf=fitted(d,'@'+str(username).lstrip('@'),230,24,16,False)
        d.text((719,682),handle,font=hf,fill=(159,168,214,255),anchor='lm')
    # Right card identifies group (not caller), same visual hierarchy as reference
    glass(base,(1154,681,1492,788),54,(32,38,84,185),(78,94,167,165))
    paste_avatar(base,group_avatar or logo,(1209,735),37,group_name,ring=(112,143,232,168))
    d=ImageDraw.Draw(base,'RGBA')
    gn,gf=fitted(d,group_name,212,28,15,True)
    d.text((1266,737),gn,font=gf,fill=WHITE,anchor='lm')
    out=io.BytesIO()
    base.convert('RGB').save(out,'JPEG',quality=92,subsampling=0,optimize=True)
    return out.getvalue()
