"""Optical inset for /msg ONLY; does not modify the reference plate, labels or counters."""
from __future__ import annotations
from io import BytesIO
from PIL import Image, ImageOps, ImageDraw, ImageFilter
from .core import circle_mask,font,clean

D=204

def inset_photo(raw, name, plate, origin):
    # Return a 204px RGBA transparent element with a feathered edge embedded
    # inside the glass. No rectangular shadow or opaque photo background.
    x,y=origin
    if not isinstance(plate,Image.Image):raise TypeError('plate must be an image')
    src=None
    if raw and len(raw)<4_000_000:
        try:
            with Image.open(BytesIO(raw)) as img:
                if img.width*img.height>16_000_000:raise ValueError('oversized group avatar')
                src=ImageOps.fit(ImageOps.exif_transpose(img).convert('RGB'),(D,D),Image.Resampling.LANCZOS)
        except (OSError,ValueError,Image.DecompressionBombError):pass
    if src is None:
        src=Image.new('RGB',(D,D),(31,32,38))
        d=ImageDraw.Draw(src)
        txt=''.join(w[0] for w in clean(name,'Group').split()[:2]).upper() or 'G'
        d.text((D//2,D//2),txt,font=font(59,True),fill=(221,225,233),anchor='mm')
    # Reflect the original plate beneath a translucent circular opening.
    backdrop=plate.crop((x,y,x+D,y+D)).convert('RGB').filter(ImageFilter.GaussianBlur(7))
    pupil=Image.blend(src,backdrop,0.045).convert('RGBA')
    ring=circle_mask(D)
    inset=Image.new('RGBA',(D,D),(0,0,0,0))
    inset.paste(pupil,(0,0),ring)
    light=Image.new('RGBA',(D,D),(0,0,0,0))
    ld=ImageDraw.Draw(light,'RGBA')
    ld.ellipse((4,4,D-5,D-5),outline=(238,244,250,115),width=3)
    ld.arc((5,5,D-6,D-6),196,329,fill=(255,255,255,180),width=4)
    ld.arc((8,8,D-9,D-9),24,151,fill=(40,44,52,165),width=5)
    inset.alpha_composite(light.filter(ImageFilter.GaussianBlur(1)))
    return inset
