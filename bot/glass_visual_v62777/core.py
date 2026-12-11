"""Reusable Pillow-only iOS-inspired compositing, bounded memory, no external image assets."""
from __future__ import annotations
from functools import lru_cache
from pathlib import Path
from io import BytesIO
import math, re
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps

WHITE=(246,248,252,255)
MUTED=(190,194,205,255)
PINK=(255,117,184,255)
FONT_REG=('/usr/share/fonts/opentype/inter/Inter-Regular.otf','/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf','/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf','/system/fonts/Roboto-Regular.ttf')
FONT_BOLD=('/usr/share/fonts/opentype/inter/InterDisplay-Bold.otf','/usr/share/fonts/opentype/inter/Inter-Bold.otf','/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf','/system/fonts/Roboto-Bold.ttf')

@lru_cache(maxsize=180)
def font(px: int, bold=False):
    for candidate in (FONT_BOLD if bold else FONT_REG):
        try:
            if Path(candidate).is_file(): return ImageFont.truetype(candidate,max(9,int(px)))
        except OSError: pass
    return ImageFont.load_default()

def clean(text, default='member', limit=140):
    s=re.sub(r'[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', ' ', str(text or ''))
    s=' '.join(s.split())[:limit].strip()
    return s or default

def fitting(draw,text,maxwidth,top=38,lowest=17,bold=True):
    text=clean(text)
    for size in range(top,lowest-1,-1):
        f=font(size,bold)
        try:
            if draw.textbbox((0,0),text,font=f)[2] <= maxwidth:return text,f
        except UnicodeError:break
    f=font(lowest,bold)
    while len(text)>1 and draw.textbbox((0,0),text+'…',font=f)[2]>maxwidth:
        text=text[:-1]
    return text+'…',f

def rect_mask(size,radius, supersample=2):
    w,h=size;fac=supersample
    mask=Image.new('L',(w*fac,h*fac),0)
    ImageDraw.Draw(mask).rounded_rectangle((0,0,w*fac-1,h*fac-1),radius*fac,fill=255)
    return mask.resize((w,h),Image.Resampling.LANCZOS)

def circle_mask(size,supersample=3):
    fac=supersample
    mask=Image.new('L',(size*fac,size*fac),0)
    ImageDraw.Draw(mask).ellipse((0,0,size*fac-1,size*fac-1),fill=255)
    return mask.resize((size,size),Image.Resampling.LANCZOS)

@lru_cache(maxsize=3)
def background(size=(1672,941), pink=False):
    w,h=size
    im=Image.new('RGB',size)
    d=ImageDraw.Draw(im)
    for y in range(h):
        v=y/max(h-1,1)
        t=int(8+11*v)
        d.line((0,y,w,y),fill=(t,t, min(27,t+6)))
    im=im.convert('RGBA')
    shapes=Image.new('RGBA',size)
    sd=ImageDraw.Draw(shapes)
    sd.ellipse((-360,-200,510,930),fill=((98,59,90,76) if pink else (127,139,170,35)))
    sd.ellipse((w-410,-250,w+400,520),fill=((195,42,108,80) if pink else (240,244,255,28)))
    sd.ellipse((w//2-300,h-120,w//2+390,h+230),fill=((255,55,130,45) if pink else (200,212,255,28)))
    im.alpha_composite(shapes.filter(ImageFilter.GaussianBlur(100)))
    return im

def bloom(im,boxes,color=(240,245,255), blur=22):
    layer=Image.new('RGBA',im.size,(0,0,0,0))
    d=ImageDraw.Draw(layer)
    for bbox, radius, alpha in boxes:
        d.rounded_rectangle(bbox,radius,fill=(*color,alpha))
    im.alpha_composite(layer.filter(ImageFilter.GaussianBlur(blur)))

def glass(im,box,radius=32,fill=(20,22,29,133),edge=(242,245,255,105),blur=22,glow=True):
    x0,y0,x1,y1=map(int,box);w=x1-x0;h=y1-y0
    if w<2 or h<2:return
    if glow:bloom(im,[(box,radius,65)],blur=17)
    mask=rect_mask((w,h),radius)
    backdrop=im.crop(box).filter(ImageFilter.GaussianBlur(blur))
    layer=Image.new('RGBA',(w,h),(0,0,0,0))
    layer.paste(backdrop,(0,0),mask)
    veil=Image.new('RGBA',(w,h),fill)
    layer.alpha_composite(Image.composite(veil,Image.new('RGBA',(w,h)),mask))
    d=ImageDraw.Draw(layer,'RGBA')
    d.rounded_rectangle((1,1,w-2,h-2),radius=radius,outline=edge,width=2)
    d.line((radius+12,4,w-radius-12,4),fill=(255,255,255,55),width=2)
    im.alpha_composite(layer,(x0,y0))

def framed_avatar(im,raw,box,name='',rounded=32,pink=False):
    x0,y0,x1,y1=map(int,box);w=x1-x0;h=y1-y0
    image=None
    if raw and len(raw)<4_000_000:
        try:
            with Image.open(BytesIO(raw)) as src:
                if src.width*src.height>18_000_000:raise ValueError('oversized image')
                image=ImageOps.fit(ImageOps.exif_transpose(src).convert('RGB'),(w,h),Image.Resampling.LANCZOS,centering=(.5,.38)).convert('RGBA')
        except (OSError,ValueError,Image.DecompressionBombError):pass
    if image is None:
        image=Image.new('RGBA',(w,h),(36,39,49,255))
        d=ImageDraw.Draw(image)
        d.ellipse((w*.32,h*.19,w*.68,h*.56),fill=(177,182,194,245))
        d.rounded_rectangle((w*.19,h*.64,w*.81,h*1.18),radius=int(w*.18),fill=(177,182,194,245))
    if rounded=='circle':mask=circle_mask(w)
    else:mask=rect_mask((w,h),int(rounded))
    tint=(255,145,192) if pink else (249,252,255)
    if rounded=='circle':
        bloom(im,[((x0-7,y0-7,x1+7,y1+7),w//2,72)],color=tint,blur=17)
    else:bloom(im,[((x0-5,y0-5,x1+5,y1+5),int(rounded)+5,86)],color=tint,blur=17)
    im.paste(image,(x0,y0),mask)
    frame=ImageDraw.Draw(im,'RGBA')
    if rounded=='circle':
        frame.ellipse((x0-4,y0-4,x1+4,y1+4),outline=(*tint,208),width=4)
    else:
        frame.rounded_rectangle((x0-3,y0-3,x1+3,y1+3),radius=int(rounded)+3,outline=(*tint,170),width=3)

def centered_text(im,text,cx,cy,max_w,px=30,small=16,bold=True,fill=WHITE):
    d=ImageDraw.Draw(im)
    s,f=fitting(d,text,max_w,px,small,bold)
    d.text((int(cx),int(cy)),s,font=f,fill=fill,anchor='mm')
    return s

def icon(im,which,box,color=WHITE):
    x,y,w,h=box;d=ImageDraw.Draw(im,'RGBA');cx=x+w//2;cy=y+h//2
    c=color
    if which=='audio':
        for shift,extent in ((-20,18),(-9,34),(3,50),(15,29),(27,15)):
            d.rounded_rectangle((cx+shift-3,cy-extent//2,cx+shift+3,cy+extent//2),radius=3,fill=c)
    elif which=='brain':
        # Mirrored cortex, connecting stem and small folds.
        d.arc((cx-26,cy-24,cx+4,cy+23),65,300,fill=c,width=4)
        d.arc((cx-4,cy-24,cx+26,cy+23),238,475,fill=c,width=4)
        d.arc((cx-25,cy-25,cx+5,cy-2),160,330,fill=c,width=3)
        d.arc((cx-5,cy-25,cx+25,cy-2),205,385,fill=c,width=3)
        d.line((cx,cy-19,cx,cy+20),fill=c,width=3)
        d.arc((cx-18,cy-5,cx-1,cy+16),160,350,fill=c,width=2)
        d.arc((cx+1,cy-5,cx+18,cy+16),195,380,fill=c,width=2)
    elif which=='crown':
        d.polygon([(x+7,y+16),(x+18,y+27),(cx,y+10),(x+w-18,y+27),(x+w-7,y+16),(x+w-14,y+h-12),(x+14,y+h-12)],fill=c)
    elif which=='users':
        d.ellipse((cx-9,cy-17,cx+9,cy+1),fill=c)
        d.rounded_rectangle((cx-19,cy+5,cx+19,cy+20),radius=9,fill=c)
        d.ellipse((cx-25,cy-10,cx-13,cy+2),fill=(*c[:3],180))
        d.ellipse((cx+13,cy-10,cx+25,cy+2),fill=(*c[:3],180))
    elif which=='check':
        d.ellipse((cx-18,cy-18,cx+18,cy+18),outline=c,width=3)
        d.line((cx-10,cy,cx-2,cy+8,cx+13,cy-10),fill=c,width=4,joint='curve')
    elif which=='wrong':
        d.ellipse((cx-18,cy-18,cx+18,cy+18),outline=c,width=3)
        d.line((cx-8,cy-8,cx+8,cy+8),fill=c,width=4)
        d.line((cx+8,cy-8,cx-8,cy+8),fill=c,width=4)
    elif which=='target':
        for r in (20,12): d.ellipse((cx-r,cy-r,cx+r,cy+r),outline=c,width=3)
        d.ellipse((cx-4,cy-4,cx+4,cy+4),fill=c)
    elif which=='file':
        d.rounded_rectangle((cx-14,cy-21,cx+14,cy+21),radius=2,outline=c,width=3)
        for dy in (-7,2,11):d.line((cx-7,cy+dy,cx+8,cy+dy),fill=c,width=2)
    elif which=='clock':
        d.ellipse((cx-19,cy-19,cx+19,cy+19),outline=c,width=3)
        d.line((cx,cy-14,cx,cy,cx+12,cy+8),fill=c,width=3)
    elif which=='calendar':
        d.rounded_rectangle((cx-21,cy-17,cx+21,cy+20),radius=4,outline=c,width=3)
        d.line((cx-20,cy-6,cx+20,cy-6),fill=c,width=3)
    elif which=='heart':
        pts=[]
        for j in range(100):
            t=j*2*math.pi/99
            pts.append((cx+1.25*math.sin(t)**3,cy))
        d.ellipse((cx-16,cy-14,cx,cy+2),fill=c)
        d.ellipse((cx,cy-14,cx+16,cy+2),fill=c)
        d.polygon([(cx-16,cy-3),(cx+16,cy-3),(cx,cy+20)],fill=c)
    elif which=='telegram':
        d.polygon([(x+10,y+27),(x+w-10,y+11),(cx+7,y+h-9),(cx-2,cy+5)],fill=c)
        d.line((cx-2,cy+5,x+w-13,y+15),fill=(32,37,43,255),width=2)

def save(im,quality=93):
    out=BytesIO();im.convert('RGB').save(out,'JPEG',quality=quality,subsampling=0,optimize=True)
    return out.getvalue()
