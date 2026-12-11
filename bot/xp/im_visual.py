"""Reference-faithful /im image (1536x864): the original blue XD design.

One group experience profile per command; no external background photo,
no brand, no decorative question marks, no additional title/header,
and no other panels beyond the user's original screenshot.
"""
from __future__ import annotations
import time
from PIL import Image, ImageDraw, ImageFilter
from .visual_common import font, fit, jpeg_bytes
from .card_assets_v6140 import circular_portrait

W,H = 1536,864
BG = (30,43,80)
PANEL = (53,94,162)
METRIC = (39,72,127)
LIGHT = (237,243,253)


def _text(draw, content, cx, cy, width, size, smallest, fill, bold=False):
    txt, face = fit(draw, str(content), width, size, smallest, bold)
    draw.text((cx,cy),txt,anchor='mm',font=face,fill=fill)


def _name(stats):
    name = ' '.join(str(stats.get('name') or '').split())
    username = str(stats.get('username') or '').strip().lstrip('@')
    if len(name)<2 or sum(ch.isalnum() for ch in name) < max(1, len(name)//3):
        return '@'+username if username else (name or 'member')
    return name


def _background():
    canvas=Image.new('RGB',(W,H),BG)
    d=ImageDraw.Draw(canvas)
    for y in range(H):
        t=y/(H-1)
        d.line((0,y,W,y),fill=(int(32-5*t),int(44-2*t),int(79+13*t)))
    # Flat classic blue panel and fine outline from the supplied XD reference.
    d.rounded_rectangle((102,96,1434,763),radius=58,fill=PANEL,
                        outline=(129,187,249),width=4)
    # Restrained interior tint; avoids the smoky/photo style that altered /im.
    soft=Image.new('RGBA',(W,H),(0,0,0,0))
    sd=ImageDraw.Draw(soft)
    sd.ellipse((310,-130,1230,370),fill=(175,205,255,13))
    soft=soft.filter(ImageFilter.GaussianBlur(65))
    return Image.alpha_composite(canvas.convert('RGBA'),soft).convert('RGB')


def _metric(d, x0, title, value, icon):
    x1=x0+326
    d.rounded_rectangle((x0,200,x1,525),radius=63,fill=METRIC,
                        outline=(99,143,206),width=3)
    cx=(x0+x1)//2
    _text(d,value,cx,332,290,76,28,(252,252,255))
    c=(169,201,244)
    if icon=='messages':
        # Circled tick matching the user's image.
        d.ellipse((cx-29,410,cx+29,468),outline=c,width=4)
        d.line(((cx-14,438),(cx-4,449),(cx+19,423)),fill=c,width=5,joint='curve')
    else:
        # Compact trophy outline.
        d.rounded_rectangle((cx-17,414,cx+17,448),radius=6,outline=c,width=4)
        d.arc((cx-32,417,cx-10,449),82,275,fill=c,width=3)
        d.arc((cx+10,417,cx+32,449),270,98,fill=c,width=3)
        d.line(((cx,448),(cx,468)),fill=c,width=4)
        d.line(((cx-21,469),(cx+21,469)),fill=c,width=4)
    _text(d,title,cx,482,290,30,17,(192,213,244))


def generate_im_card(stats, avatar=None, daily=None, chat_name='group', cover=None, brand=None):
    # Keep compatibility with the previous renderer's positional/keyword API.
    del chat_name,cover,brand
    canvas=_background(); d=ImageDraw.Draw(canvas)
    message_count=max(0,int(stats.get('messages') or 0))
    rank=stats.get('rank')
    rank_label='#'+str(rank) if rank not in (None,'','—') else '—'
    percent=max(0.0,min(100.0,float(stats.get('percent') or 0.0)))
    today_str=time.strftime('%Y-%m-%d',time.gmtime())
    today=next((max(0,int(row.get('messages') or 0)) for row in (daily or [])
                if str(row.get('day'))==today_str),0)
    rank_today = stats.get('today_rank')
    if not today:
        rank_today='—'
    elif rank_today not in (None,'','—'):
        rank_today='#'+str(rank_today)
    else:
        rank_today='—'
    _metric(d,176,'Messages',f'{message_count:,}'.replace(',','.'),'messages')
    _metric(d,1037,'Ranking',rank_label,'ranking')
    _text(d,"Today's messages",340,568,328,23,17,(182,202,232))
    _text(d,"Today's rank",1198,568,330,23,17,(182,202,232))
    for rect, val in (((176,593,502,689),str(today)),((1037,593,1363,689),str(rank_today))):
        d.rounded_rectangle(rect,radius=43,fill=(42,76,139),outline=(112,157,222),width=3)
        _text(d,val,(rect[0]+rect[2])//2,642,286,52,20,(250,251,254))

    # Avatar and XP progress badge are aligned to x=768, like the XD reference.
    d.ellipse((613,224,930,540),fill=(80,119,197),outline=(141,186,243),width=7)
    d.ellipse((624,236,919,528),fill=(75,111,184),outline=(117,160,225),width=8)
    if avatar:
        circular_portrait(canvas,avatar,(640,253,904,517),name=_name(stats).lstrip('@'))
    else:
        # Reference fallback: a quiet silhouette, never a giant initial glyph.
        portrait = Image.new('RGBA',(264,264),(0,0,0,0))
        pd = ImageDraw.Draw(portrait)
        pd.ellipse((0,0,263,263),fill=(21,43,72,255))
        pd.ellipse((92,47,172,127),fill=(163,185,223,255))
        pd.rounded_rectangle((46,132,218,264),radius=56,fill=(163,185,223,255))
        canvas.paste(portrait,(640,253),portrait)
    d=ImageDraw.Draw(canvas)
    d.rounded_rectangle((707,140,866,206),radius=32,fill=(255,255,252))
    p=f'{percent:.1f}%' if percent>=0.1 else '<0.1%'
    _text(d,p,786,173,148,40,22,(7,8,11),True)
    username=str(stats.get('username') or '').strip().lstrip('@')
    _text(d,_name(stats),770,620,480,66,24,(251,252,255))
    if username:
        _text(d,'@'+username,770,705,460,37,18,(192,211,239))
    return jpeg_bytes(canvas,quality=94)
