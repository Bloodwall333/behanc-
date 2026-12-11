"""Media Guard /d: 1536x960 true-data daily Top 3 Chatters in warm glass.

This renderer never generates fictional counts or user information. The inputs
come from the group-scoped, local-day SQLite query in d_top_v6272.
"""
from __future__ import annotations
from datetime import datetime
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps
import math

W,H=1536,960
BOLD=("/usr/share/fonts/truetype/inter/Inter-Bold.otf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/system/fonts/Roboto-Bold.ttf")
REG=("/usr/share/fonts/truetype/inter/Inter-Regular.otf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/system/fonts/Roboto-Regular.ttf")
@lru_cache(maxsize=48)
def font(sz,bold=False):
    for path in (BOLD if bold else REG):
        try:return ImageFont.truetype(path,int(sz))
        except OSError:continue
    return ImageFont.load_default(size=int(sz))

def shorten(draw,s,maxw,sz,bold=True):
    s=''.join(ch for ch in str(s) if ch.isprintable()).strip() or 'member'
    for step in range(sz,17,-2):
        f=font(step,bold)
        if draw.textbbox((0,0),s,font=f)[2]<=maxw:return s,f
    f=font(18,bold)
    while s and draw.textbbox((0,0),s+'…',font=f)[2]>maxw:s=s[:-1]
    return (s+'…' if s else '…'),f

def backdrop():
    # Built using composited gradients, without external wallpapers or logos.
    base=Image.new('RGBA',(W,H))
    d=ImageDraw.Draw(base)
    for y in range(H):
        q=y/(H-1)
        d.line((0,y,W,y),fill=(int(9+8*q),int(7+5*q),int(10+5*q),255))
    lights=((800,530,590,(157,56,12,108)),(1208,720,470,(162,47,14,80)),
            (356,700,450,(124,50,31,66)),(770,160,560,(158,82,31,60)))
    for x,y,r,c in lights:
        layer=Image.new('RGBA',(W,H))
        ImageDraw.Draw(layer).ellipse((x-r,y-r,x+r,y+r),fill=c)
        base=Image.alpha_composite(base,layer.filter(ImageFilter.GaussianBlur(r*.53)))
    # Low-luminance specks; no stars over faces or information.
    speck=ImageDraw.Draw(base,'RGBA')
    for x,y,r in ((143,118,2),(1386,94,2),(1243,277,1),(225,271,1),(1435,355,2),
                  (422,152,1),(985,210,1)):
        speck.ellipse((x-r,y-r,x+r,y+r),fill=(244,182,127,46))
    return base

def glass_rect(base,box,radius,*,tint=(43,37,34,118),blur=19,highlight=(255,216,179,40)):
    # Gaussian-blurred copy of actual content under an alpha-blended frosted pane.
    x0,y0,x1,y1=map(int,box)
    w,h=x1-x0,y1-y0
    under=base.crop((x0,y0,x1,y1)).filter(ImageFilter.GaussianBlur(blur)).convert('RGBA')
    overlay=Image.new('RGBA',(w,h),tint)
    under=Image.alpha_composite(under,overlay)
    mask=Image.new('L',(w,h))
    ImageDraw.Draw(mask).rounded_rectangle((0,0,w-1,h-1),radius=radius,fill=255)
    base.paste(under,(x0,y0),mask)
    # Reflection only, no hard border frame.
    refl=Image.new('RGBA',(w,h))
    d=ImageDraw.Draw(refl)
    if highlight is not None:
        d.rounded_rectangle((2,2,w-3,h-3),radius=radius,outline=highlight,width=2)
    base.alpha_composite(refl,(x0,y0))

def mask_rounded(size,radius):
    m=Image.new('L',size)
    ImageDraw.Draw(m).rounded_rectangle((0,0,size[0]-1,size[1]-1),radius=radius,fill=255)
    return m

def photo(raw,size,initials,position):
    width,height=size
    try:
        if not raw:raise OSError('missing avatar')
        with Image.open(BytesIO(raw)) as pic:
            if pic.width*pic.height>10_000_000:raise ValueError('avatar too large')
            pic=ImageOps.exif_transpose(pic)
            face=ImageOps.fit(pic.convert('RGB'),(width,height),Image.Resampling.LANCZOS,centering=(.5,.34)).convert('RGBA')
    except (OSError,ValueError):
        face=Image.new('RGBA',(width,height))
        fd=ImageDraw.Draw(face)
        pal=position
        for yy in range(height):
            a=yy/height
            fd.line((0,yy,width,yy),fill=(int(pal[0]*(.8-a*.19)),int(pal[1]*(.8-a*.19)),int(pal[2]*(.8-a*.19)),255))
        letters=''.join(x[:1] for x in initials.lstrip('@').split()[:2]).upper() or '?'
        fd.text((width//2,height//2-12),letters,font=font(91,True),anchor='mm',fill=(245,232,223,244))
    mask=mask_rounded((width,height),min(49,width//6))
    face.putalpha(mask)
    return face

def text_gradient(base,at,text,f,top,bottom,anchor='mm'):
    # Multicolour rank lettering with no hard outline.
    x,y=at
    box=ImageDraw.Draw(base).textbbox((x,y),text,font=f,anchor=anchor)
    if box[2]<=box[0] or box[3]<=box[1]:return
    mask=Image.new('L',base.size)
    ImageDraw.Draw(mask).text((x,y),text,font=f,anchor=anchor,fill=255)
    layer=Image.new('RGBA',base.size)
    ld=ImageDraw.Draw(layer)
    y0,y1=box[1],box[3]
    for iy in range(max(0,y0),min(H,y1+1)):
        a=(iy-y0)/max(1,y1-y0)
        ld.line((max(0,box[0]),iy,min(W,box[2]),iy),fill=tuple(int(top[j]*(1-a)+bottom[j]*a) for j in range(3))+(255,))
    base.paste(layer,(0,0),mask)

def card(base,record,photo_bytes,rank,x,top_y,wide,tall,palette):
    name=record.get('username')
    display=('@'+name.lstrip('@') if name else str(record.get('name') or 'member'))
    count=max(0,int(record['messages']))
    outer=(x-16,top_y-25,x+wide+16,top_y+tall+80)
    # Large soft bloom behind each card, with warmer, strongest first place.
    glow=Image.new('RGBA',(W,H))
    ImageDraw.Draw(glow).rounded_rectangle((outer[0]+18,outer[1]+30,outer[2]-18,outer[3]-45),radius=80,
                                          fill=palette+(93 if rank==1 else 65,))
    base.alpha_composite(glow.filter(ImageFilter.GaussianBlur(42)))
    glass_rect(base,outer,48,tint=(palette[0]//4+19,palette[1]//4+16,palette[2]//4+17,127),blur=23,
               highlight=(255,229,204,27))
    # Photo edges disappear naturally into the glass; no thick colored frame.
    pic=photo(photo_bytes,(wide,tall),display,palette)
    base.alpha_composite(pic,(x,top_y))
    glass_rect(base,(x+6,top_y+tall-81,x+wide-6,top_y+tall-6),27,tint=(7,7,10,183),blur=12,
               highlight=None)
    d=ImageDraw.Draw(base)
    label,lf=shorten(d,display,wide-34,36 if rank==1 else 31,True)
    d.text((x+wide//2,top_y+tall-43),label,font=lf,anchor='mm',fill=(250,247,242))
    ctext=f'{count:,} messages'
    n,nf=shorten(d,ctext,wide+45,45 if rank==1 else 37,True)
    d.text((x+wide//2,top_y+tall+48),n,font=nf,anchor='mm',fill=(251,246,241))
    ty=top_y-98
    top=(255,252,244)
    bottom=palette
    text_gradient(base,(x+wide//2,ty),f'#{rank}',font(95 if rank==1 else 81,True),top,bottom)

def render_top3(rows,photos=(),*,date_text,icon='',title='Top 3 Chatters'):
    """Render real rows in rank order [#1, #2, #3]; never invent users."""
    if len(rows)>3:rows=rows[:3]
    image=backdrop()
    d=ImageDraw.Draw(image)
    title,tf=shorten(d,title,1300,89,True)
    d.text((W//2,142),title,font=tf,anchor='mm',fill=(255,251,247))
    d.text((W//2,219),str(date_text),font=font(39),anchor='mm',fill=(228,205,193))
    # Icon is optional, configured by command arguments; not hardwired artwork.
    if icon:
        glyph,gf=shorten(d,icon,190,44,True)
        d.text((W//2,62),glyph,font=gf,anchor='mm',fill=(245,193,109))
    if not rows:
        d.text((W//2,505),'No messages recorded today',font=font(52,True),anchor='mm',fill=(233,210,193))
    # center foremost; keep horizontal order rank 2, rank 1, rank 3.
    if len(rows)>1:
        card(image,rows[1],photos[1] if len(photos)>1 else None,2,104,466,355,320,(221,218,215))
    if len(rows)>2:
        card(image,rows[2],photos[2] if len(photos)>2 else None,3,1078,466,355,320,(177,73,38))
    if rows:
        card(image,rows[0],photos[0] if photos else None,1,574,409,387,367,(255,180,62))
    result=BytesIO()
    image.convert('RGB').save(result,format='JPEG',quality=91,optimize=True,subsampling=0)
    return result.getvalue()
