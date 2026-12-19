"""Landscape emerald glass quotes, rendered locally with real message text."""
from __future__ import annotations
from functools import lru_cache
import io
import math
from pathlib import Path
import re
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageChops

SIZE = (1280, 800)
FONT_PATHS = (
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf',
    '/system/fonts/Roboto-Regular.ttf',
)

def font(size):
    for path in FONT_PATHS:
        if Path(path).is_file():
            return ImageFont.truetype(path,size)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()

@lru_cache(maxsize=1)
def backdrop():
    w,h = SIZE
    low = Image.new('RGB',(320,200))
    pixels = low.load()
    for y in range(low.height):
        for x in range(low.width):
            nx,ny = x/319,y/199
            a = math.exp(-((nx-.15)**2/.22+(ny-.12)**2/.34))
            b = math.exp(-((nx-.86)**2/.27+(ny-.83)**2/.28))
            c = math.exp(-((nx-.58)**2/.10+(ny-.38)**2/.16))
            pixels[x,y] = (int(3+15*a+4*b+3*c),
                           int(25+85*a+30*b+21*c),
                           int(20+49*a+21*b+13*c))
    im = low.resize(SIZE,Image.Resampling.LANCZOS).convert('RGBA')
    shape = Image.new('RGBA',SIZE)
    d = ImageDraw.Draw(shape)
    d.ellipse((780,-95,1430,555),outline=(116,239,169,80),width=35)
    d.arc((798,-77,1412,537),35,245,fill=(197,255,219,100),width=3)
    d.ellipse((-170,565,400,1100),outline=(41,143,101,70),width=45)
    im.alpha_composite(shape.filter(ImageFilter.GaussianBlur(8)))
    card = (64,68,w-64,h-68)
    mask = Image.new('L',SIZE)
    ImageDraw.Draw(mask).rounded_rectangle(card,radius=44,fill=255)
    shadow = Image.new('RGBA',SIZE)
    shifted = ImageChops.offset(mask,0,24).filter(ImageFilter.GaussianBlur(25))
    shadow.putalpha(shifted.point(lambda p:int(p*.58)))
    im.alpha_composite(shadow)
    transmitted = im.filter(ImageFilter.GaussianBlur(23))
    transmitted.alpha_composite(Image.new('RGBA',SIZE,(165,232,191,29)))
    im = Image.composite(transmitted,im,mask)
    gloss = Image.new('RGBA',SIZE)
    gd = ImageDraw.Draw(gloss)
    for y in range(card[1]+2,card[3]-2):
        k = (y-card[1])/(card[3]-card[1])
        gd.line((card[0]+2,y,card[2]-2,y),fill=(237,255,245,int(23*(1-k)**2)))
    clipped = Image.new('RGBA',SIZE)
    clipped.paste(gloss,(0,0),mask)
    im.alpha_composite(clipped)
    edges = Image.new('RGBA',SIZE)
    ed = ImageDraw.Draw(edges)
    ed.rounded_rectangle(card,radius=44,outline=(198,255,222,95),width=2)
    ed.rounded_rectangle((67,71,w-67,h-71),radius=41,outline=(225,255,236,31),width=1)
    ed.arc((64,68,152,156),180,270,fill=(244,255,247,180),width=3)
    ed.line((110,69,w-140,69),fill=(230,255,241,130),width=2)
    ed.line((w-65,115,w-65,h-135),fill=(137,219,175,60),width=2)
    ed.line((120,h-69,w-120,h-69),fill=(1,39,25,125),width=3)
    im.alpha_composite(edges)
    shine = Image.new('RGBA',SIZE)
    ImageDraw.Draw(shine).ellipse((780,55,1200,145),fill=(220,255,232,22))
    im.alpha_composite(shine.filter(ImageFilter.GaussianBlur(22)))
    return im

def wrap(text, face, width):
    measure = ImageDraw.Draw(Image.new('L',(1,1)))
    result = []
    for paragraph in text.splitlines():
        if not paragraph.strip():
            if result and result[-1] != '':
                result.append('')
            continue
        line = ''
        for word in paragraph.split():
            candidate = (line+' '+word).strip()
            if measure.textlength(candidate,font=face)<=width:
                line=candidate
                continue
            if line:
                result.append(line)
                line=''
            if measure.textlength(word,font=face)<=width:
                line=word
            else:
                for ch in word:
                    if measure.textlength(line+ch,font=face)>width:
                        result.append(line)
                        line=''
                    line += ch
        if line:
            result.append(line)
    return result

def layout(text):
    text = re.sub(r'\n{3,}','\n\n',str(text).strip())
    if not text or len(text)>800:
        raise ValueError('use a quote with one to eight hundred characters')
    for size in range(64,23,-2):
        face=font(size)
        lines=wrap(text,face,1024)
        step=round(size*1.38)
        if len(lines)*step<=380:
            return lines,face,step
    raise ValueError('this quote has too many lines for a readable card')

def fit_author(author, width):
    face=font(27)
    draw=ImageDraw.Draw(Image.new('L',(1,1)))
    author=str(author or 'User').strip()
    if draw.textlength(author,font=face)<=width:
        return author,face
    while author and draw.textlength(author+'…',font=face)>width:
        author=author[:-1]
    return author+'…',face

def quote_photo(text, author, username=None, avatar=None):
    from .quote_be113 import render_quote
    return render_quote(text, author, username, avatar)
