"""Bounded Unicode text and portrait layers; no network or counters."""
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
ASSETS=Path(__file__).resolve().parent/'assets'
LOCK=threading.RLock()
FONT_CACHE=OrderedDict()

def clean(value,limit=180):
    # Keep emoji ZWJ/variation sequences, combining marks and RTL characters;
    # reject control characters and bidi override/control injection.
    text=unicodedata.normalize('NFC',str(value or ''))
    return ''.join(ch for ch in text if (ch in ('\u200d','\ufe0f') or
        unicodedata.category(ch) not in ('Cc','Cf','Cs'))).strip()[:limit]
@lru_cache(maxsize=1)
def coverage():
    data=json.loads((ASSETS/'fonts/coverage.json').read_text())
    return {k:([p[0] for p in v],v) for k,v in data.items()}
def supported(face,ch):
    if ch.isspace() or ch in ('\u200d','\ufe0f'):return True
    starts,ranges=coverage()[face];idx=bisect_right(starts,ord(ch))-1
    return idx>=0 and ord(ch)<=ranges[idx][1]
def face_for(cluster,preferred='DisplayItalic.ttf'):
    # Emoji presentation is selected before ordinary Unicode punctuation.
    emoji=any(ord(c)>=0x1f000 or c=='\ufe0f' for c in cluster)
    faces=['Emoji.ttf',preferred,'Unicode.ttf','Arabic.ttf','CJK.ttf'] if emoji else [
        preferred,'Unicode.ttf','Arabic.ttf','CJK.ttf','Emoji.ttf']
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
        found=ImageFont.truetype(str(ASSETS/'fonts'/face),int(size))
        FONT_CACHE[key]=found
        while len(FONT_CACHE)>40:FONT_CACHE.popitem(last=False)
    else:FONT_CACHE.move_to_end(key)
    return found
def runs(text,preferred='DisplayItalic.ttf'):
    result=[]
    for item in clusters(text):
        face=face_for(item,preferred)
        if result and result[-1][0]==face:result[-1]=(face,result[-1][1]+item)
        else:result.append((face,item))
    return result
def measure(text,size,preferred='DisplayItalic.ttf'):
    rs=runs(text,preferred)
    width=sum(font(face,size).getlength(value) for face,value in rs)
    return width,rs
def text_layer(text,box,maximum,minimum=12,*,bright=True,face='DisplayItalic.ttf',colors=None,align='center'):
    text=clean(text);x0,y0,x1,y1=box;bw=x1-x0;bh=y1-y0
    scale=2
    # Include real glyph bearings in bounds; reserve a glow gutter inside box.
    def make(size):
        width,rs=measure(text,size*scale,face)
        layer=Image.new('L',(max(8,int(width+80)),max(8,int((bh+80)*scale))))
        draw=ImageDraw.Draw(layer);x=12
        baseline=int((bh+35)*scale)
        for glyph_face,value in rs:
            f=font(glyph_face,size*scale);draw.text((x,baseline),value,font=f,fill=255,anchor='ls')
            x+=f.getlength(value)
        bounds=layer.getbbox()
        if not bounds:return Image.new('L',(1,1))
        return layer.crop(bounds)
    # Width fitting happens before allocating a raster for an unbounded name.
    while measure(text,minimum*scale,face)[0]>(bw-18)*scale:
        cs=clusters(text)
        if len(cs)<3:break
        text=''.join(cs[:-2])+'…'
    low,high=minimum,maximum;size=minimum
    while low<=high:
        candidate=(low+high)//2
        if measure(text,candidate*scale,face)[0]<=(bw-18)*scale:size=candidate;low=candidate+1
        else:high=candidate-1
    mask=make(size)
    mask=mask.resize((max(1,mask.width//scale),max(1,mask.height//scale)),Image.Resampling.LANCZOS)
    # For pathological one-glyph cases, final contain avoids border clipping.
    if mask.width>bw-6 or mask.height>bh-6:mask=ImageOps.contain(mask,(bw-6,bh-6),Image.Resampling.LANCZOS)
    local=Image.new('RGBA',(bw,bh));alpha=Image.new('L',(bw,bh))
    alpha.paste(mask,(4 if align=='left' else (bw-mask.width)//2,(bh-mask.height)//2))
    if bright:
        haze=alpha.filter(ImageFilter.GaussianBlur(4.0)).point(lambda p:min(112,int(p*.75)))
        glow=Image.new('RGBA',(bw,bh),(57,108,255,0));glow.putalpha(haze);local.alpha_composite(glow)
    # Icy white with cobalt refraction on the lower edge of glyphs.
    gradient=Image.new('RGBA',(1,bh))
    values=[]
    top,bottom=colors or ((242,247,255),(190,208,255))
    for y in range(bh):
        f=y/max(1,bh-1);values.append(tuple(int(a+(b-a)*f) for a,b in zip(top,bottom))+(255,))
    gradient.putdata(values);gradient=gradient.resize((bw,bh));gradient.putalpha(alpha)
    local.alpha_composite(gradient)
    return local,text
def initials(name):
    parts=clean(name).split()
    return ''.join(p[0] for p in (parts[:1]+parts[-1:] if len(parts)>1 else parts))[:2].upper() or '?'
