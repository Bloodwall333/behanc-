"""Bounded sticker OCR: independent frames, image variants and conservative text scoring."""
from __future__ import annotations
import asyncio
import io
import logging
import os
import re
import shutil
from PIL import Image, ImageFilter, ImageOps, ImageEnhance
from ..clean_suite_v62714 import ocr as legacy

LOG=logging.getLogger('media_guard.ocr62715')


def image_variants(raw):
    with Image.open(io.BytesIO(raw)) as origin:
        if origin.width*origin.height > 9_000_000:
            return []
        src=ImageOps.exif_transpose(origin).convert('RGB')
    scale=min(4, max(1, int(1300/max(1,src.width))))
    if scale>1 and src.width*scale*src.height*scale<=9_000_000:
        src=src.resize((src.width*scale,src.height*scale), Image.Resampling.LANCZOS)
    gs=ImageOps.autocontrast(ImageOps.grayscale(src))
    sharp=ImageEnhance.Sharpness(gs).enhance(2.0).filter(ImageFilter.UnsharpMask(radius=1.3,percent=135))
    # White-on-dark captions and black-on-white captions should both survive.
    outputs=[]
    for img in (gs, sharp, ImageOps.invert(gs)):
        buff=io.BytesIO(); img.save(buff,format='PNG'); outputs.append(buff.getvalue())
    return outputs


def text_score(raw):
    if not raw:return -100
    chars=sum(c.isalpha() for c in raw)
    cyr=sum('А'<=c<='я' or c in 'Ёё' for c in raw)
    words=re.findall(r'[А-Яа-яЁёA-Za-z]{2,}',raw)
    nonprint=sum(c=='�' for c in raw)
    return chars + 2*len(words) + 0.2*cyr - nonprint*4 - max(0,len(raw)-200)*.2


async def frame(raw,seconds=0.0):
    if not shutil.which('ffmpeg') or not raw or len(raw)>4_000_000:return b''
    command=['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-i','pipe:0']
    if seconds:command.extend(['-ss',str(float(seconds))])
    command.extend(['-an','-vf','scale=1024:-2:flags=lanczos','-frames:v','1',
                    '-f','image2pipe','-vcodec','png','pipe:1'])
    try:return await legacy._run(command,raw,timeout=7)
    except (OSError,ValueError):return b''


async def recognize_image(raw,lang):
    try: samples=await asyncio.to_thread(image_variants,raw)
    except (OSError,ValueError):return ''
    best=''; best_sc=-100
    for img in samples:
        for psm in ('6','11'):
            try:
                data=await legacy._run(['tesseract','stdin','stdout','-l',lang,'--psm',psm],img,timeout=5)
            except (OSError,ValueError):
                continue
            s=data.decode('utf8','replace').strip()[:2000]
            score=text_score(s)
            if score>best_sc:best,best_sc=s,score
        if best_sc>=45:break
    return best if best_sc>=3 and sum(c.isalpha() for c in best)>=2 else ''


async def extract_reply_text(message,bot):
    reply=getattr(message,'reply_to_message',None)
    if reply is None:return ''
    content=getattr(reply,'text',None) or getattr(reply,'caption',None)
    if content:return content
    sticker=getattr(reply,'sticker',None)
    photos=getattr(reply,'photo',None)
    if not sticker and not photos:return ''
    if not shutil.which('tesseract'):return ''
    installed=await legacy.langs_available()
    lang=legacy.languages(installed)
    if not lang:return ''
    try:
        item=sticker if sticker else photos[-1]
        if sticker and getattr(sticker,'is_animated',False):
            item=getattr(sticker,'thumbnail',None) or getattr(sticker,'thumb',None)
            if item is None:return ''
        blob=await legacy._get_media(bot,item)
        if not blob:return ''
        if sticker and getattr(sticker,'is_video',False):
            candidates=[]
            # First frame is ALWAYS attempted even for a short WEBM clip.
            for seconds in (0.0,0.7,1.5):
                decoded=await frame(blob,seconds)
                if decoded:
                    value=await recognize_image(decoded,lang)
                    if value:candidates.append(value)
                if candidates and text_score(max(candidates,key=text_score))>65:break
            if not candidates:return ''
            return max(candidates,key=text_score)[:2500]
        return (await recognize_image(blob,lang))[:2500]
    except asyncio.CancelledError:raise
    except Exception as exc:
        LOG.info('Sticker OCR unavailable: %s',type(exc).__name__)
        return ''
