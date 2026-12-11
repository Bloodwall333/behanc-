"""Pure Pillow, dynamic /w /ship /d image renderers, no external fonts or resources."""
from __future__ import annotations
import io, math, hashlib, random
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

P=(166,66,255); G=(252,248,255); V=(203,147,255)
FONT_PATHS=(('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf','/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'),('/system/fonts/NotoSans-Bold.ttf','/system/fonts/NotoSans-Regular.ttf'))
@lru_cache(maxsize=110)
def font(size,heavy=True):
    for bold,plain in FONT_PATHS:
        p=bold if heavy else plain
        if Path(p).is_file():return ImageFont.truetype(p,max(8,int(size)))
    return ImageFont.load_default()

def fitting(draw,text,maxwidth,size=36,minimum=16,bold=True):
    label=' '.join(str(text or '').split()) or 'member'
    for point in range(size,minimum-1,-1):
        f=font(point,bold)
        if draw.textbbox((0,0),label,font=f)[2]<=maxwidth:return label,f
    f=font(minimum,bold)
    while len(label)>1 and draw.textbbox((0,0),label+'…',font=f)[2]>maxwidth:label=label[:-1]
    return label+'…',f

def linear(w,h,upper=(7,3,21),lower=(24,7,54)):
    im=Image.new('RGB',(w,h))
    d=ImageDraw.Draw(im)
    for y in range(h):
        t=y/max(1,h-1)
        d.line((0,y,w,y),fill=tuple(int(a+(b-a)*t) for a,b in zip(upper,lower)))
    return im.convert('RGBA')

def layer_glow(base,objects,radius=28):
    glow=Image.new('RGBA',base.size)
    d=ImageDraw.Draw(glow)
    for shape,box,fill in objects:
        if shape=='round':d.rounded_rectangle(box,radius=min(35,(box[3]-box[1])//3),fill=fill)
        elif shape=='ellipse':d.ellipse(box,fill=fill)
        elif shape=='line':d.line(box,fill=fill,width=4)
    base.alpha_composite(glow.filter(ImageFilter.GaussianBlur(radius)))

def stars(base,seed=133):
    w,h=base.size; r=random.Random(seed); d=ImageDraw.Draw(base)
    for _ in range(86):
        x=r.randrange(0,w);y=r.randrange(0,h);s=r.choice((1,1,1,2,3,4))
        alpha=r.randrange(30,130)
        d.ellipse((x-s,y-s,x+s,y+s),fill=(190,97,255,alpha))
    for x,y,size in ((int(w*.06),int(h*.18),14),(int(w*.92),int(h*.1),13),(int(w*.96),int(h*.78),15),(int(w*.04),int(h*.78),10)):
        d.polygon([(x,y-size*2),(x+size//3,y-size//3),(x+size*2,y),(x+size//3,y+size//3),(x,y+size*2),(x-size//3,y+size//3),(x-size*2,y),(x-size//3,y-size//3)],fill=(193,119,255,160))

def energy(base,seed=44):
    """Low-cost procedural violet light streaks, no baked-in text/photos."""
    width,height=base.size
    rnd=random.Random(seed)
    wash=Image.new('RGBA',(width,height))
    d=ImageDraw.Draw(wash)
    for i in range(28):
        x=rnd.randrange(-width//2,width+width//2)
        y=rnd.randrange(-height//3,height+height//3)
        dx=rnd.randrange(100,350)
        dy=rnd.randrange(250,600)
        d.line((x,y,x+dx,y-dy),fill=(134+rnd.randrange(55),25+rnd.randrange(65),255,rnd.randrange(18,52)),width=rnd.randrange(1,5))
    base.alpha_composite(wash.filter(ImageFilter.GaussianBlur(8)))
    d=ImageDraw.Draw(base)
    for i in range(13):
        x=rnd.randrange(0,width);y=rnd.randrange(0,height)
        d.line((x,y,x+rnd.randrange(15,150),y-rnd.randrange(80,250)),fill=(171,90,255,rnd.randrange(18,58)),width=1)

def composite_portrait(base,data,box,name='',radius=24):
    x,y,x2,y2=map(int,box);size=(x2-x,y2-y)
    if size[0]<=0 or size[1]<=0:return
    portrait=None
    if data:
        try:
            with Image.open(io.BytesIO(data)) as source:
                if source.width*source.height<=16_000_000:
                    portrait=ImageOps.fit(ImageOps.exif_transpose(source).convert('RGB'),size,Image.Resampling.LANCZOS,centering=(.5,.34))
        except (OSError,ValueError,Image.DecompressionBombError):pass
    if portrait is None:
        portrait=Image.new('RGB',size,(39,19,89));d=ImageDraw.Draw(portrait)
        xmid=size[0]//2;ymid=size[1]//2;s=min(size)
        d.ellipse((xmid-s*.18,ymid-s*.30,xmid+s*.18,ymid+s*.07),fill=(147,102,207))
        d.rounded_rectangle((xmid-s*.3,ymid+s*.12,xmid+s*.3,ymid+s*.60),radius=int(s*.12),fill=(147,102,207))
        initials=''.join(s[0].upper() for s in str(name).lstrip('@').split()[:2] if s)
        if initials:d.text((xmid,ymid),initials,anchor='mm',font=font(max(15,s//5)),fill=G)
    mask=Image.new('L',size);ImageDraw.Draw(mask).rounded_rectangle((0,0,size[0]-1,size[1]-1),radius=radius,fill=255)
    base.paste(portrait.convert('RGBA'),(x,y),mask)

def box_panel(base,box,radius=26,fill=(23,10,50,228),outline=(171,79,255,240),width=3,glow=True):
    if glow:layer_glow(base,[('round',box,(140,34,252,125))],radius=15)
    d=ImageDraw.Draw(base);d.rounded_rectangle(box,radius=radius,fill=fill,outline=outline,width=width)
    x,y,x2,y2=box
    if x2-x>40:d.line((x+radius,y+2,x2-radius,y+2),fill=(214,149,255,105),width=2)

def txtcenter(base,text,x,y,size,fill=G,heavy=True):
    ImageDraw.Draw(base).text((x,y),str(text),anchor='mm',font=font(size,heavy),fill=fill)

def cover_crop(base,cover,rect,opacity=170):
    if not cover:return False
    x,y,x2,y2=rect;sz=(x2-x,y2-y)
    try:
        with Image.open(io.BytesIO(cover)) as im:
            if im.width*im.height>20_000_000:return False
            pic=ImageOps.fit(ImageOps.exif_transpose(im).convert('RGBA'),sz,Image.Resampling.LANCZOS)
            mask=Image.new('L',sz,0);ImageDraw.Draw(mask).rounded_rectangle((0,0,*sz),radius=30,fill=255)
            black=Image.new('RGBA',sz,(6,2,22,opacity));pic=Image.alpha_composite(pic,black)
            base.paste(pic,(x,y),mask)
            return True
    except (ValueError,OSError,Image.DecompressionBombError):return False

def jpeg(base,q=89):
    b=io.BytesIO();base.convert('RGB').save(b,'JPEG',quality=q,optimize=True,subsampling=0)
    return b.getvalue()

def _num(v):return f'{int(v):,}'

def _progress(messages):
    from ..xp.xp_engine import calculate_progress
    return calculate_progress(max(0,int(messages)))

def render_w(rows,avatars=None,group_name='group',banner=None):
    """Compatibility signature for xp.controller.generate_w_card."""
    avatars=avatars or {};rows=list(rows[:10]);W,H=1440,1710
    base=linear(W,H,(8,3,30),(16,3,50));energy(base,73);stars(base,73)
    layer_glow(base,[('ellipse',(-140,-140,700,430),(143,36,250,60)),('ellipse',(950,120,1760,920),(96,24,220,60))],75)
    hero=(56,44,1384,320);box_panel(base,hero,32,outline=(185,69,255,240))
    cover_crop(base,banner,(58,46,1382,318),opacity=130)
    d=ImageDraw.Draw(base)
    d.rounded_rectangle((89,79,274,126),radius=22,fill=(41,5,83,235),outline=(202,85,255,235),width=2)
    d.text((115,91),'♛  RANKING',font=font(20),fill=(251,213,255))
    d.text((86,134),'top',font=font(80),fill=G)
    d.text((258,134),'10',font=font(80),fill=(191,70,255))
    name,face=fitting(d,group_name,920,29,16)
    d.text((90,242),name,font=face,fill=(239,214,250))
    d.rounded_rectangle((56,339,1384,402),radius=21,fill=(36,11,75,240),outline=(155,64,230,205),width=2)
    for label,x in [('RANK',95),('MEMBER',252),('XP / MESSAGES',1030)]:d.text((x,361),label,font=font(19,False),fill=(215,174,243))
    for ix,r in enumerate(rows):
        y=416+ix*123
        box_panel(base,(58,y,1382,y+110),radius=20,fill=(21+ix%2*4,6,55,238),outline=(171,69,247,240),width=2,glow=ix<3)
        medal=[(250,188,93),(181,169,255),(255,122,187)][ix] if ix<3 else (154,106,240)
        d=ImageDraw.Draw(base)
        d.rounded_rectangle((66,y+7,211,y+103),radius=20,fill=(*medal,65),outline=(*medal,235),width=2)
        txtcenter(base,f'#{ix+1}',137,y+58,43,G)
        if ix<3:txtcenter(base,'♛',137,y+19,22,medal)
        composite_portrait(base,avatars.get(r['user_id']),(233,y+17,306,y+92),r.get('name',''),radius=37)
        d=ImageDraw.Draw(base)
        n,f=fitting(d,r.get('name') or 'member',475,30,17);d.text((324,y+19),n,font=f,fill=G)
        handle='@'+str(r['username']).lstrip('@') if r.get('username') else ''
        if handle:
            uname,face=fitting(d,handle,430,19,13,False);d.text((324,y+63),uname,font=face,fill=(197,154,230))
        stats=_progress(r.get('messages',0));xp=int(r.get('xp',0))
        d.rounded_rectangle((830,y+31,956,y+73),radius=17,fill=(53,14,120,210),outline=(168,78,255,205),width=2)
        txtcenter(base,f"Lv. {stats['level']}",893,y+52,19,G)
        d=ImageDraw.Draw(base);d.text((976,y+13),_num(r.get('messages',0)),font=font(31),fill=G)
        d.text((976,y+53),f'{_num(xp)} XP',font=font(17,False),fill=(192,153,235))
        d.rounded_rectangle((1174,y+49,1350,y+66),radius=9,fill=(56,24,101),outline=(156,80,250),width=1)
        extent=int(172*max(0,min(1,stats['fill_ratio'])))
        if extent>=3:d.rounded_rectangle((1176,y+51,1176+extent,y+64),radius=6,fill=(207,109,255))
    ImageDraw.Draw(base).text((71,1656),'OBSERVED GROUP MESSAGES  •  RANKED BY XP',font=font(18,False),fill=(185,145,225))
    return jpeg(base)

def _heart_shape(draw,center=(768,355),scale=1,fill=255):
    # Parametric heart silhouette mask. Geometry remains consistent at 0..100% fill.
    cx,cy=center
    pts=[]
    for i in range(501):
        t=i/500*2*math.pi
        x=16*math.sin(t)**3
        y=13*math.cos(t)-5*math.cos(2*t)-2*math.cos(3*t)-math.cos(4*t)
        pts.append((int(cx+x*scale),int(cy-y*scale)))
    draw.polygon(pts,fill=fill)

def _score(a,b):
    a,b=sorted((int(a),int(b)))
    salt=f'mediaguard-ship-v1:{a}:{b}'.encode()
    return int.from_bytes(hashlib.sha256(salt).digest()[:4],'big')%101

def render_ship(left,right,avatar_left=None,avatar_right=None,percent=None,bot_icon=None,brand_handle='@villeproxy'):
    """Preserves old renderer positional args; explicit percent comes from stable IDs."""
    W,H=1536,768;pct=max(0,min(100,int(percent or 0)))
    base=linear(W,H,(20,5,15),(71,21,19));stars(base,17)
    layer_glow(base,[('ellipse',(445,64,1093,670),(255,54,109,100))],55)
    for box,pic,name,outline in [((101,199,386,484),avatar_left,left,(86,76,255)),((1151,199,1436,484),avatar_right,right,(255,204,218))]:
        box_panel(base,(box[0]-5,box[1]-5,box[2]+5,box[3]+5),radius=48,outline=(*outline,240),fill=(*outline,45))
        composite_portrait(base,pic,box,name,radius=40)
    # Heart with a strictly clipped liquid fill proportion.
    mask=Image.new('L',(W,H),0);_heart_shape(ImageDraw.Draw(mask),scale=15.5)
    halo=Image.new('RGBA',(W,H),(255,87,172,255));halo.putalpha(mask.filter(ImageFilter.GaussianBlur(25)))
    base.alpha_composite(halo)
    body=Image.new('RGBA',(W,H),(0,0,0,0));hd=ImageDraw.Draw(body)
    _heart_shape(hd,scale=15.0,fill=(250,115,173,255))
    bodymask=Image.new('L',(W,H),0);_heart_shape(ImageDraw.Draw(bodymask),scale=15.0)
    overlay=Image.new('RGBA',(W,H),(0,0,0,0))
    o=ImageDraw.Draw(overlay); top=118;bottom=584;limit=bottom-(bottom-top)*(pct/100)
    wave=[(xx,int(limit+8*math.sin((xx-500)/53))) for xx in range(500,1037,8)]
    o.polygon(wave+[(1036,bottom+16),(500,bottom+16)],fill=(255,45,113,240))
    overlay.putalpha(Image.composite(overlay.getchannel('A'),Image.new('L',(W,H),0),bodymask))
    body=Image.alpha_composite(body,overlay)
    gloss=Image.new('RGBA',(W,H));gd=ImageDraw.Draw(gloss)
    gd.ellipse((620,171,760,230),fill=(255,250,255,82))
    gloss=gloss.filter(ImageFilter.GaussianBlur(13));body.alpha_composite(gloss)
    base.alpha_composite(body)
    box_panel(base,(633,323,903,425),radius=38,fill=(255,136,195,224),outline=(255,198,222,250),glow=False)
    txtcenter(base,f'{pct}%',768,374,72,G)
    d=ImageDraw.Draw(base)
    for s,x in ((left,245),(right,1293)):
        label,ff=fitting(d,s,380,42,19);d.text((x,559),label,anchor='mm',font=ff,fill=G)
    # Gold/amber capsule and official-looking paper-plane glyph without an external logo.
    box_panel(base,(566,638,971,725),radius=42,fill=(255,182,91,255),outline=(255,221,146,245),glow=True)
    d=ImageDraw.Draw(base)
    d.ellipse((597,650,663,716),fill=(23,24,31))
    d.polygon([(611,684),(653,663),(643,700),(628,691),(622,702)],fill=(248,248,255))
    handle,ff=fitting(d,brand_handle or '@villeproxy',248,34,17)
    d.text((683,681),handle,font=ff,fill=(24,17,30),anchor='lm')
    # Use the admin-provided emblem above the heart when configured.
    if bot_icon:
        try:
            with Image.open(io.BytesIO(bot_icon)) as icon:
                if icon.width*icon.height<10_000_000:
                    image=ImageOps.contain(icon.convert('RGBA'),(78,78),Image.Resampling.LANCZOS)
                    base.alpha_composite(image,((W-image.width)//2,9))
        except (ValueError,OSError,Image.DecompressionBombError):pass
    return jpeg(base,90)

def render_d(rows,avatars=None,logo=None,banner=None,*,moment=None):
    rows=list(rows[:3]);avatars=avatars or {};W,H=1536,864
    base=linear(W,H,(8,2,29),(29,5,56));energy(base,28);stars(base,28)
    layer_glow(base,[('ellipse',(250,130,1290,820),(135,20,255,110))],70)
    box_panel(base,(90,49,1446,265),radius=44,fill=(30,8,76,225),outline=(198,98,255,255))
    cover_crop(base,banner,(92,51,1444,263),opacity=158)
    txtcenter(base,'Top 3 Chatters',768,142,75,G)
    if moment is None:
        from zoneinfo import ZoneInfo
        moment=datetime.now(ZoneInfo('America/Bahia'))
    txtcenter(base,moment.strftime('%B %d, %Y').upper(),768,221,22,(219,181,250),False)
    if logo:
        try:
            with Image.open(io.BytesIO(logo)) as icon:
                if icon.width*icon.height<=8_000_000:
                    image=ImageOps.contain(icon.convert('RGBA'),(80,80),Image.Resampling.LANCZOS)
                    base.alpha_composite(image,((W-image.width)//2,3))
        except (ValueError,OSError,Image.DecompressionBombError):pass
    else:
        txtcenter(base,'✦',768,47,45,(244,169,255))
    cards=[(2,107,388,407,381),(1,546,319,446,454),(3,1024,388,407,381)]
    for place,x,y,width,height in cards:
        item=rows[place-1] if len(rows)>=place else None
        if not item:continue
        border={1:(252,184,108),2:(182,168,255),3:(247,110,193)}[place]
        box_panel(base,(x,y,x+width,y+height),radius=35,fill=(30,10,77,235),outline=(*border,255),width=4)
        txtcenter(base,f'#{place}',x+width//2,y+31 if place==1 else y-22,60,G)
        if place==1:txtcenter(base,'♛',x+width//2,y-30,36,(255,219,154))
        mx=35;photo=(x+mx,y+59,x+width-mx,y+height-93)
        composite_portrait(base,avatars.get(item['user_id']),photo,item.get('name',''),radius=35)
        d=ImageDraw.Draw(base)
        d.rounded_rectangle((x+46,y+height-160,x+width-46,y+height-95),radius=28,fill=(13,5,37,229),outline=(168,94,255,245),width=2)
        name='@'+str(item['username']).lstrip('@') if item.get('username') else item.get('name','member')
        value,f=fitting(d,name,width-112,30,16)
        txtcenter(base,value,x+width//2,y+height-127, f.size,G)
        msg=f"{_num(item.get('messages',0))} messages"
        txtcenter(base,msg,x+width//2,y+height-45,31,G)
    return jpeg(base,90)
