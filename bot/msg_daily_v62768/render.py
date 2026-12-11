"""Visual compositor using the original, text-free glass reference plate.

No generated or cached statistics are embedded in the plate. Pillow drawing
happens from a worker thread so the Telegram/voice asyncio loop stays free.
"""
from __future__ import annotations
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import re
from PIL import Image,ImageOps,ImageDraw,ImageFont,ImageFilter
from .stats import DailySnapshot
from ..glass_visual_v62777.msg_photo import inset_photo

SIZE=1254
PLATE=Path(__file__).with_name('glass_template.webp')
FONT_BOLD=(
    '/usr/share/fonts/opentype/inter/InterDisplay-SemiBold.otf',
    '/usr/share/fonts/truetype/inter/Inter-SemiBold.otf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/truetype/lato/Lato-Bold.ttf',
    '/system/fonts/Roboto-Bold.ttf',
)
FONT_REG=(
    '/usr/share/fonts/opentype/inter/InterDisplay-Regular.otf',
    '/usr/share/fonts/truetype/inter/Inter-Regular.otf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/lato/Lato-Regular.ttf',
    '/system/fonts/Roboto-Regular.ttf',
)

def _font(px:int,bold:bool=False):
    for path in (FONT_BOLD if bold else FONT_REG):
        if Path(path).is_file():
            return ImageFont.truetype(path,px)
    return ImageFont.load_default(size=px)

@lru_cache(maxsize=1)
def _template() -> Image.Image:
    with Image.open(PLATE) as im:
        if im.size!=(SIZE,SIZE):
            raise ValueError('Invalid glass template dimensions')
        return im.convert('RGB').copy()

def _clean(s:str)->str:
    # Keep unicode (emoji/accents) but discard direction controls and newlines.
    return re.sub(r'[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', ' ',str(s or 'Group')).strip() or 'Group'

def _fit(d:ImageDraw.ImageDraw,value:str,max_width:int,px:int=46,minimum:int=22,bold:bool=True):
    txt=_clean(value)
    for n in range(px,minimum-1,-2):
        font=_font(n,bold)
        if d.textbbox((0,0),txt,font=font,stroke_width=0)[2]<=max_width:
            return txt,font
    font=_font(minimum,bold)
    while len(txt)>1 and d.textbbox((0,0),txt+'…',font=font)[2]>max_width:
        txt=txt[:-1]
    return txt+'…',font

def _avatar(blob:bytes|None,name:str)->Image.Image:
    d=204
    source=None
    if blob:
        try:
            with Image.open(BytesIO(blob)) as original:
                if original.width*original.height>16_000_000:
                    raise ValueError('avatar resolution limit exceeded')
                original=ImageOps.exif_transpose(original)
                source=ImageOps.fit(original.convert('RGB'),(d,d),method=Image.Resampling.LANCZOS)
        except (OSError,ValueError):
            source=None
    if source is None:
        source=Image.new('RGB',(d,d),(27,29,36))
        brush=ImageDraw.Draw(source)
        for y in range(d):
            val=int(22+(y/d)*20)
            brush.line((0,y,d,y),fill=(val,val+1,val+4))
        initials=''.join(w[0] for w in _clean(name).split()[:2]).upper() or 'G'
        brush.text((d//2,d//2),initials,font=_font(58,True),fill=(218,223,229),anchor='mm')
    mask=Image.new('L',(d,d),0)
    ImageDraw.Draw(mask).ellipse((0,0,d-1,d-1),fill=255)
    circle=Image.new('RGBA',(d,d),(0,0,0,0))
    circle.paste(source,(0,0),mask)
    ImageDraw.Draw(circle).ellipse((1,1,d-2,d-2),outline=(230,236,245,230),width=3)
    return circle

def render_card(group_name:str,snapshot:DailySnapshot,photo:bytes|None=None)->bytes:
    im=_template().copy().convert('RGBA')
    draw=ImageDraw.Draw(im)
    name=_clean(group_name)
    im.alpha_composite(inset_photo(photo,name,im,(538,252)),(538,252))
    # Same locations/typographic hierarchy as the user's reference image.
    name_text,name_font=_fit(draw,name,685,46,22,True)
    draw.text((640,493),name_text,anchor='mm',font=name_font,fill=(250,251,253,255),stroke_width=0)
    draw.text((640,544),'Mensagens diárias',anchor='mm',font=_font(27),fill=(201,204,211,255))

    text=f'{snapshot.observed:,}' if snapshot.observed is not None else '—'
    count,count_font=_fit(draw,text,535,143,56,True)
    # Soft light bloom behind the primary number without weakening sharp text.
    layer=Image.new('RGBA',im.size,(0,0,0,0))
    ld=ImageDraw.Draw(layer)
    ld.text((640,687),count,anchor='mm',font=count_font,fill=(242,243,247,52))
    im.alpha_composite(layer.filter(ImageFilter.GaussianBlur(8)))
    draw=ImageDraw.Draw(im)
    draw.text((640,687),count,anchor='mm',font=count_font,fill=(252,253,255,255))
    label='mensagens hoje' if snapshot.observed is not None else 'sem dados verificáveis'
    txt,f=_fit(draw,label,540,36,22,False)
    draw.text((640,790),txt,anchor='mm',font=f,fill=(212,214,223,255))

    # Clock is a genuine vector element, not the example text from the plate.
    draw.ellipse((452,882,493,923),outline=(229,233,240,239),width=3)
    draw.line((472,890,472,904),fill=(239,241,246,255),width=3)
    draw.line((472,904,483,912),fill=(239,241,246,255),width=3)
    when=snapshot.end_local.strftime('%H:%M')
    timeline=f'Desde 00:00 Até {when}'
    txt,f=_fit(draw,timeline,421,28,20,False)
    draw.text((692,905),txt,anchor='mm',font=f,fill=(247,247,251,255))
    # Precise caveat: observed messages can be fewer than all chat messages
    # if the bot was offline or privacy mode limited what it received.
    note,nf=_fit(draw,snapshot.coverage_note,455,17,14,False)
    draw.text((640,962),note,anchor='mm',font=nf,fill=(161,165,173,255))
    result=BytesIO()
    im.convert('RGB').save(result,'JPEG',quality=92,optimize=True,subsampling=0)
    return result.getvalue()
