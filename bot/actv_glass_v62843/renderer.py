"""Native-resolution reference plate with bounded antialiased data layers.

No network, database operations, generated users or template portraits at runtime.
Only Pillow and Python stdlib. All drawing runs on a worker, behind one lock.
"""
from __future__ import annotations
from bisect import bisect_right
from collections import OrderedDict
from functools import lru_cache
import io
import json
import logging
import math
from pathlib import Path
import threading
import time
import unicodedata
import warnings
from PIL import Image,ImageChops,ImageDraw,ImageFilter,ImageFont,ImageOps

LOG=logging.getLogger('media_guard.actv43')
ASSETS=Path(__file__).resolve().parent/'assets'
W,H=1536,819
LOCK=threading.RLock()
# Font files are shared with rankings_glass (identical bytes); coverage.json stays local.
SHARED_FONTS=Path(__file__).resolve().parent.parent/'rankings_glass_v62844'/'assets'/'fonts'
FONT_CACHE=OrderedDict()
PORTRAITS={'group':(145,296,415,566),'member':(555,641,653,739),'chip':(1154,674,1228,748)}
BOXES={'title':(344,25,1214,151),'percent':(632,343,913,475),
       'cycle':(681,522,860,544),'summary':(650,547,885,569),
       'remaining':(1122,310,1379,478),'name':(672,653,972,699),
       'username':(677,706,967,740),'chip':(1238,690,1465,728)}

def metrics(messages,goal=100):
    today=max(0,int(messages));goal=max(1,int(goal))
    if today==0:return 0.0,goal,1,0
    cycle=(today-1)//goal+1;within=(today-1)%goal+1
    return 100.0*within/goal,goal-within,cycle,within

def clean(value,limit=180):
    # Keep emoji ZWJ/variation sequences, combining marks and RTL characters;
    # reject control characters and bidi override/control injection.
    text=unicodedata.normalize('NFC',str(value or ''))
    return ''.join(ch for ch in text if (ch in ('\u200d','\ufe0f') or
        unicodedata.category(ch) not in ('Cc','Cf','Cs'))).strip()[:limit]

@lru_cache(maxsize=1)
def static():
    with Image.open(ASSETS/'static.png') as im:
        if im.size!=(W,H):raise ValueError('Unexpected /actv reference dimensions')
        return im.convert('RGB')

@lru_cache(maxsize=1)
def coverage():
    data=json.loads((ASSETS/'fonts/coverage.json').read_text())
    return {k:([p[0] for p in v],v) for k,v in data.items()}

def supported(face,ch):
    if ch.isspace() or ch in ('\u200d','\ufe0f'):return True
    starts,ranges=coverage()[face];idx=bisect_right(starts,ord(ch))-1
    return idx>=0 and ord(ch)<=ranges[idx][1]

def face_for(cluster):
    # Emoji presentation is selected before ordinary Unicode punctuation.
    emoji=any(ord(c)>=0x1f000 or c=='\ufe0f' for c in cluster)
    faces=['Emoji.ttf','DisplayItalic.ttf','Unicode.ttf','Arabic.ttf','CJK.ttf'] if emoji else [
        'DisplayItalic.ttf','Unicode.ttf','Arabic.ttf','CJK.ttf','Emoji.ttf']
    found=next((f for f in faces if all(supported(f,ch) for ch in cluster)),None)
    if found is None:
        # Symbols outside the bundled faces (✧ ♡ ☾ ...) come from system DejaVu
        # when present; an absolute path joins cleanly onto the fonts folder.
        from ..glyphs import _free, _has
        for system in ('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',):
            if Path(system).is_file() and all(_free(ch) or _has(system,ord(ch)) for ch in cluster):
                return system
        found='Unicode.ttf'
    return found

def clusters(text):
    result=[]
    for char in text:
        if result and (unicodedata.combining(char) or char in ('\u200d','\ufe0f') or result[-1].endswith('\u200d')):
            result[-1]+=char
        else:result.append(char)
    return result

def font(face,size):
    key=(face,int(size));found=FONT_CACHE.get(key)
    if found is None:
        found=ImageFont.truetype(str(SHARED_FONTS/face),int(size))
        FONT_CACHE[key]=found
        while len(FONT_CACHE)>40:FONT_CACHE.popitem(last=False)
    else:FONT_CACHE.move_to_end(key)
    return found

def runs(text):
    result=[]
    for item in clusters(text):
        face=face_for(item)
        if result and result[-1][0]==face:result[-1]=(face,result[-1][1]+item)
        else:result.append((face,item))
    return result

def measure(text,size):
    rs=runs(text)
    width=sum(font(face,size).getlength(value) for face,value in rs)
    return width,rs

def text_layer(text,box,maximum,minimum=12,*,bright=True):
    text=clean(text);x0,y0,x1,y1=box;bw=x1-x0;bh=y1-y0
    scale=2
    # Include real glyph bearings in bounds; reserve a glow gutter inside box.
    def make(size):
        width,rs=measure(text,size*scale)
        layer=Image.new('L',(max(8,int(width+80)),max(8,int((bh+80)*scale))))
        draw=ImageDraw.Draw(layer);x=12
        baseline=int((bh+35)*scale)
        for face,value in rs:
            f=font(face,size*scale);draw.text((x,baseline),value,font=f,fill=255,anchor='ls')
            x+=f.getlength(value)
        bounds=layer.getbbox()
        if not bounds:return Image.new('L',(1,1))
        return layer.crop(bounds)
    # Width fitting happens before allocating a raster for an unbounded name.
    while measure(text,minimum*scale)[0]>(bw-18)*scale:
        cs=clusters(text)
        if len(cs)<3:break
        text=''.join(cs[:-2])+'…'
    low,high=minimum,maximum;size=minimum
    while low<=high:
        candidate=(low+high)//2
        if measure(text,candidate*scale)[0]<=(bw-18)*scale:size=candidate;low=candidate+1
        else:high=candidate-1
    mask=make(size)
    mask=mask.resize((max(1,mask.width//scale),max(1,mask.height//scale)),Image.Resampling.LANCZOS)
    # For pathological one-glyph cases, final contain avoids border clipping.
    if mask.width>bw-6 or mask.height>bh-6:mask=ImageOps.contain(mask,(bw-6,bh-6),Image.Resampling.LANCZOS)
    local=Image.new('RGBA',(bw,bh));alpha=Image.new('L',(bw,bh))
    alpha.paste(mask,((bw-mask.width)//2,(bh-mask.height)//2))
    if bright:
        haze=alpha.filter(ImageFilter.GaussianBlur(4.0)).point(lambda p:min(112,int(p*.75)))
        glow=Image.new('RGBA',(bw,bh),(57,108,255,0));glow.putalpha(haze);local.alpha_composite(glow)
    # Icy white with cobalt refraction on the lower edge of glyphs.
    gradient=Image.new('RGBA',(1,bh))
    colors=[]
    for y in range(bh):
        f=y/max(1,bh-1);colors.append((int(242-52*f),int(247-39*f),255,255))
    gradient.putdata(colors);gradient=gradient.resize((bw,bh));gradient.putalpha(alpha)
    local.alpha_composite(gradient)
    return local,text

def put_text(canvas,text,key,maximum,minimum=12,bright=True,layout=None):
    box=BOXES[key];layer,shown=text_layer(text,box,maximum,minimum,bright=bright)
    canvas.paste(layer,box[:2],layer)
    if layout is not None:layout[key]={'box':box,'shown':shown}

def put_title(canvas,text,layout):
    words=text.split(' ',1)
    if len(words)<2 or len(words[0])>12:
        return put_text(canvas,text,'title',139,28,layout=layout)
    x0,y0,x1,y1=BOXES['title']
    width=min(330,int(measure(words[0],139)[0])+22)
    boxes=[(x0,y0,x0+width,y1),(x0+width+12,65,x1,145)]
    shown=[]
    for value,box,size in zip(words,boxes,(139,67)):
        layer,label=text_layer(value,box,size,24)
        canvas.paste(layer,box[:2],layer);shown.append(label)
    layout['title']={'box':BOXES['title'],'shown':' '.join(shown)}

@lru_cache(maxsize=1)
def arc_texture():
    size=440;center=220;radius=190;width=26;im=Image.new('RGBA',(size,size))
    # Built once: polished annulus, lit from upper right and lower left.
    pixels=im.load()
    for y in range(size):
        for x in range(size):
            dx=x-center;dy=y-center;r=math.hypot(dx,dy)
            distance=abs(r-radius)
            if distance>width/2+1:continue
            edge=max(0,min(1,width/2+.8-distance))
            angle=math.atan2(dy,dx)
            light=max(0,math.cos(angle+.85))**24+max(0,math.cos(angle-2.4))**28*.7
            inner=max(0,1-distance/(width/2))
            pixels[x,y]=(min(255,int(80+40*inner+140*light)),min(255,int(145+24*inner+95*light)),255,int(255*edge))
    return im

def progress(canvas,percent):
    if percent<=0:return
    size=440;sc=2
    wedge=Image.new('L',(size*sc,size*sc));draw=ImageDraw.Draw(wedge)
    cx=cy=220*sc;radius=190*sc;width=26*sc
    if percent>=100:draw.ellipse((cx-radius-width,cy-radius-width,cx+radius+width,cy+radius+width),fill=255)
    else:
        end=-90+3.6*percent
        draw.pieslice((0,0,size*sc-1,size*sc-1),-90,end,fill=255)
        for angle in (-90,end):
            a=math.radians(angle);x=cx+radius*math.cos(a);y=cy+radius*math.sin(a)
            draw.ellipse((x-width/2,y-width/2,x+width/2,y+width/2),fill=255)
    wedge=wedge.resize((size,size),Image.Resampling.LANCZOS)
    ring=arc_texture().copy();alpha=ImageChops.multiply(ring.getchannel('A'),wedge);ring.putalpha(alpha)
    # The original foreground pill occludes the circular band at y=622.
    crop=622-(435-220)
    ImageDraw.Draw(alpha).rectangle((0,crop,size,size),fill=0);ring.putalpha(alpha)
    canvas.paste(ring,(765-220,435-220),ring)

def initials(name):
    parts=clean(name).split()
    return ''.join(p[0] for p in (parts[:1]+parts[-1:] if len(parts)>1 else parts))[:2].upper() or '?'

def portrait(canvas,raw,name,key):
    box=PORTRAITS[key];size=box[2]-box[0];scale=2;side=size*scale
    valid=False
    if isinstance(raw,(bytes,bytearray)) and 0<len(raw)<=2_000_000:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error',Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(raw)) as source:
                    if source.width*source.height>10_000_000:raise ValueError('Portrait too large')
                    if source.format not in ('JPEG','PNG','WEBP'):raise ValueError('Portrait format')
                    source.draft('RGB',(side,side))
                    photo=ImageOps.fit(ImageOps.exif_transpose(source).convert('RGB'),(side,side),Image.Resampling.LANCZOS)
                    valid=True
        except (OSError,ValueError,Image.DecompressionBombError,Image.DecompressionBombWarning):valid=False
    if not valid:
        photo=Image.new('RGB',(side,side),(9,21,44));d=ImageDraw.Draw(photo)
        d.ellipse((-side//3,-side//2,side,side),fill=(17,45,91))
        letters=initials(name);f=font('Unicode.ttf',int(side*.29));d.text((side/2,side/2),letters,font=f,fill=(208,229,255),anchor='mm')
    photo=photo.convert('RGBA');overlay=Image.new('RGBA',(side,side));d=ImageDraw.Draw(overlay)
    # Reflections are clipped with the portrait, preserving original rim.
    d.polygon([(-side*.2,side*.22),(side*.5,-side*.2),(side*.64,-side*.2),(-side*.2,side*.38)],fill=(211,239,255,22))
    d.ellipse((side*.1,-side*.7,side*1.2,side*.22),fill=(216,241,255,19))
    photo.alpha_composite(overlay);photo=photo.resize((size,size),Image.Resampling.LANCZOS)
    mask=Image.new('L',(side,side));ImageDraw.Draw(mask).ellipse((1,1,side-2,side-2),fill=255)
    mask=mask.resize((size,size),Image.Resampling.LANCZOS)
    canvas.paste(photo,box[:2],mask)
    return valid

def draw_scene(*,group_name,total_today,target_name,username=None,avatar=None,
               group_avatar=None,goal=100,requester_name='',requester_avatar=None,logo=None,
               output='JPEG',return_layout=False):
    started=time.perf_counter()
    with LOCK:
        canvas=static().copy();pct,left,cycle,within=metrics(total_today,goal)
        group=clean(group_name) or 'Unnamed group';name=clean(target_name) or 'Unnamed member'
        layout={}
        progress(canvas,pct)
        portrait(canvas,group_avatar,group,'group');portrait(canvas,avatar,name,'member');portrait(canvas,group_avatar,group,'chip')
        put_title(canvas,group,layout)
        put_text(canvas,f'{pct:.0f}%','percent',156,42,layout=layout)
        put_text(canvas,f'Cycle {cycle} • {within}/{max(1,int(goal))}','cycle',19,10,bright=False,layout=layout)
        put_text(canvas,f'{max(0,int(total_today)):,} today • {max(0,int(total_today))//max(1,int(goal))} cycles complete','summary',14,9,bright=False,layout=layout)
        put_text(canvas,f'{left:,}','remaining',214,26,layout=layout)
        put_text(canvas,name,'name',40,18,layout=layout)
        handle='@'+clean(username).lstrip('@') if clean(username) else 'No username'
        put_text(canvas,handle,'username',28,14,bright=False,layout=layout)
        put_text(canvas,group,'chip',25,13,bright=False,layout=layout)
        blob=io.BytesIO()
        if output=='PNG':canvas.save(blob,'PNG',compress_level=3)
        elif output=='JPEG':canvas.save(blob,'JPEG',quality=94,subsampling=0)
        else:raise ValueError('Unsupported render format')
        raw=blob.getvalue();canvas.close()
    LOG.info('ACTV43 RENDER | elapsed_ms=%.1f bytes=%d size=%dx%d',(time.perf_counter()-started)*1000,len(raw),W,H)
    if return_layout:return raw,layout
    return raw
