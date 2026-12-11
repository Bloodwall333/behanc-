from __future__ import annotations
import io,warnings
from functools import lru_cache
from PIL import Image,ImageDraw,ImageOps,ImageChops
from .common import ASSETS,font,initials,text_layer

GOLD=((255,246,201),(226,182,100));SILVER=((245,251,255),(190,214,235));BRONZE=((255,224,210),(217,155,125))

@lru_cache(maxsize=2)
def base(kind):
    with Image.open(ASSETS/(kind+'_static.png')) as im:return im.convert('RGB')

def label(canvas,value,box,size,*,face='Bold.ttf',colors=None,minimum=10,bright=False,align='center'):
    layer,shown=text_layer(value,box,size,minimum,face=face,colors=colors,bright=bright,align=align)
    canvas.paste(layer,box[:2],layer)
    return shown

def photo(canvas,raw,name,box,*,bottom=None):
    size=box[2]-box[0];sc=2;side=size*sc;valid=False
    if isinstance(raw,(bytes,bytearray)) and 0<len(raw)<=2_000_000:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error',Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(raw)) as source:
                    if source.width*source.height>10_000_000 or source.format not in ('JPEG','PNG','WEBP'):raise ValueError('Photo limit')
                    source.draft('RGB',(side,side));image=ImageOps.fit(ImageOps.exif_transpose(source).convert('RGB'),(side,side),Image.Resampling.LANCZOS);valid=True
        except (OSError,ValueError,Image.DecompressionBombError,Image.DecompressionBombWarning):pass
    if not valid:
        image=Image.new('RGB',(side,side),(12,19,28));d=ImageDraw.Draw(image)
        d.ellipse((-side*.4,-side*.5,side,side),fill=(29,45,66));d.text((side/2,side/2),initials(name),font=font('Unicode.ttf',max(12,int(side*.3))),fill=(222,234,246),anchor='mm')
    layer=image.convert('RGBA');reflection=Image.new('RGBA',(side,side));draw=ImageDraw.Draw(reflection)
    draw.polygon([(-side*.1,side*.1),(side*.45,-side*.1),(side*.58,-side*.1),(-side*.1,side*.3)],fill=(225,242,255,22));layer.alpha_composite(reflection)
    mask=Image.new('L',(side,side));ImageDraw.Draw(mask).ellipse((1,1,side-2,side-2),fill=255)
    layer=layer.resize((size,size),Image.Resampling.LANCZOS);mask=mask.resize((size,size),Image.Resampling.LANCZOS)
    if bottom is not None:ImageDraw.Draw(mask).rectangle((0,bottom-box[1],size,size),fill=0)
    canvas.paste(layer,box[:2],mask)
    return valid

def encode(canvas,output):
    stream=io.BytesIO()
    if output=='PNG':canvas.save(stream,'PNG',compress_level=3)
    elif output=='JPEG':canvas.save(stream,'JPEG',quality=94,subsampling=0)
    else:raise ValueError('Unknown image format')
    return stream.getvalue()
