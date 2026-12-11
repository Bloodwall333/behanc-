"""Imagem oficial vertical de /w. Somente dados da classificação fornecidos pelo XP existente.

Não executa SQL, não usa rede, não define outra progressão e não modifica DB.
Imagem limpa pré-calculada; nenhuma etapa de inpainting ou blur global ocorre no bot.
"""
from __future__ import annotations
import logging
import time
from functools import lru_cache
from PIL import Image, ImageDraw
from .common import ASSETS, LOCK, clean
from .layers import label, encode, GOLD, SILVER, BRONZE
from ..behanc_optimizer_v62948.avatar import photo  # BEHANC_OPTIMIZER_62948

SIZE = (864, 1536)
CENTERS = (790, 860, 929, 998, 1068, 1137, 1206, 1276, 1345, 1414)
LOG = logging.getLogger('media_guard.rank46.w')

@lru_cache(maxsize=1)
def _official_base():
    with Image.open(ASSETS / 'w_photo_clean_v62846.png') as image:
        if image.size != SIZE:
            raise ValueError('Invalid official /w artwork resolution')
        return image.convert('RGB')

AVATAR_CX = 183.5  # measured centre of the metal disc baked into each row


def _avatar(canvas, raw, name, y, theme):
    """Photo that fully covers the art's disc, plus a clean antialiased ring.

    The photo used to be a 48 px circle on a 53 px disc that is not perfectly
    centred in the artwork, so the metal showed unevenly around it and the
    picture looked out of its circle. Now the photo covers the whole disc and
    a thin ring in the rank colour (gold, silver, bronze) closes it.
    """
    half = 27.5
    box = (int(AVATAR_CX - half), int(y - half), int(AVATAR_CX + half), int(y + half))
    photo(canvas, raw, name, box)
    scale = 4
    size = int((half + 4) * 2 * scale)
    ring = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(ring)
    centre = size / 2
    top, bottom = theme
    steps = 24
    for i in range(steps):
        t = i / (steps - 1)
        colour = tuple(int(top[k] + (bottom[k] - top[k]) * t) for k in range(3)) + (255,)
        y0 = int(size * i / steps)
        y1 = int(size * (i + 1) / steps)
        band = Image.new('RGBA', (size, size), (0, 0, 0, 0))
        r = (half + 1.2) * scale
        ImageDraw.Draw(band).ellipse((centre - r, centre - r, centre + r, centre + r),
                                     outline=colour, width=int(2.2 * scale))
        clip = Image.new('L', (size, size), 0)
        ImageDraw.Draw(clip).rectangle((0, y0, size, y1), fill=255)
        ring.paste(band, (0, 0), Image.composite(band.getchannel('A'), clip, clip))
    # a hair-thin dark line between photo and ring keeps the edge crisp
    r = (half + 0.1) * scale
    draw.ellipse((centre - r, centre - r, centre + r, centre + r), outline=(6, 10, 16, 150), width=scale)
    ring = ring.resize((size // scale, size // scale), Image.Resampling.LANCZOS)
    at = (int(round(AVATAR_CX - ring.width / 2)), int(round(y - ring.height / 2)))
    canvas.paste(ring, at, ring)


def _blank_row(canvas, y):
    """Paint an unused row as empty glass: no avatar, no plaque, empty bar."""
    from PIL import ImageFilter
    box=(150,y-29,646,y+29)
    strip=canvas.crop((box[0],box[1],box[2],box[3]))
    # Row colour = darkest band of the row interior, so the patch blends in.
    colour=tuple(sorted(strip.resize((1,8)).getdata(),key=sum)[1])
    patch=Image.new('RGB',strip.size,colour)
    mask=Image.new('L',strip.size,0)
    ImageDraw.Draw(mask).rounded_rectangle((2,2,strip.width-3,strip.height-3),radius=14,fill=255)
    canvas.paste(patch,box[:2],mask.filter(ImageFilter.GaussianBlur(3)))
    # The sample avatar sphere sticks out above the row band: cover it too.
    disc=Image.new('L',canvas.size,0)
    ImageDraw.Draw(disc).ellipse((153,y-33,213,y+33),fill=255)
    canvas.paste(Image.new('RGB',canvas.size,colour),(0,0),disc.filter(ImageFilter.GaussianBlur(2)))
    _progress(canvas,y,0.0,SILVER)

def _progress(canvas, y, ratio, palette):
    """Atualiza apenas o miolo da trilha; o contorno luminoso original é estático."""
    x0,x1=656,797
    track=Image.new('RGBA',(x1-x0+1,16),(0,0,0,0))
    d=ImageDraw.Draw(track)
    d.rounded_rectangle((1,1,140,14),radius=6,fill=(11,18,28,255))
    d.line([(5,2),(136,2)],fill=(127,145,166,37),width=1)
    if ratio is not None:
        fraction=max(0.,min(1.,float(ratio)))
        count=min(136,int(round(136*fraction)))
        if count:
            left,right=palette
            d.rounded_rectangle((2,3,1+count,11),radius=min(4,count//2),fill=left+(248,))
            for xx in range(2,2+count):
                v=(xx-2)/max(1,count-1)
                col=tuple(round(a+(b-a)*v) for a,b in zip(left,right))
                d.line((xx,4,xx,9),fill=col+(250,),width=1)
            d.line((3,4,1+count,4),fill=(255,255,255,87),width=1)
    canvas.paste(track,(x0,y-8),track)

def render(rows, avatars, *, output='JPEG', return_layout=False):
    start=time.perf_counter()
    layout=[]
    if len(rows)>10:
        raise ValueError('Ranking /w limited to top 10')
    with LOCK:
        canvas=_official_base().copy()
        for index,y in enumerate(CENTERS):
            if index>=len(rows):
                # The artwork has a sample avatar, plaque and bar baked into every
                # row; an unused row used to show that phantom member. Clear it.
                _blank_row(canvas,y)
                continue
            row=rows[index]
            uid=int(row['user_id'])
            name=clean(row.get('name')) or f'User {uid}'
            handle=('@'+clean(row['username']).lstrip('@')) if row.get('username') else 'No username'
            theme=(GOLD,SILVER,BRONZE)[index] if index<3 else SILVER
            _avatar(canvas,avatars.get(uid),name,y,theme)
            label(canvas,name,(229,y-31,453,y+3),25,minimum=12,align='left',face='Bold.ttf',
                  colors=((250,250,250),(219,228,240)))
            label(canvas,handle,(231,y+5,451,y+27),15,minimum=10,align='left',face='Unicode.ttf',
                  colors=((223,233,242),(173,194,214)))
            label(canvas,'Lv. '+str(row['level']),(465,y-14,526,y+13),15,minimum=9,
                  face='Bold.ttf',colors=theme)
            xp=int(row['xp'])
            label(canvas,f'{xp:,}',(580,y-30,650,y+5),21,minimum=10,
                  face='Bold.ttf',colors=((249,251,255),(205,223,243)))
            nxt=row.get('xp_next')
            next_text='MAX' if row.get('maximum') else ('Next '+f'{int(nxt):,}'+' XP' if nxt is not None else '—')
            label(canvas,next_text,(575,y+8,653,y+26),11,minimum=8,face='Unicode.ttf',
                  colors=((223,233,244),(171,187,202)))
            ratio=row.get('fill_ratio')
            _progress(canvas,y,ratio,theme)
            layout.append({'rank':index+1,'user_id':uid,'name':name,
                           'level':int(row['level']),'xp':xp,'xp_next':nxt,'fill_ratio':ratio})
        raw=encode(canvas,output)
        canvas.close()
    LOG.info('RANK46 W | members=%d elapsed_ms=%.1f size=%d',len(rows),(time.perf_counter()-start)*1000,len(raw))
    return (raw,layout) if return_layout else raw
