"""Explicit reply-only OCR for static, video and previewable animated stickers."""
from __future__ import annotations
import asyncio
import io
import logging
import os
import re
import shutil
from PIL import Image, ImageEnhance, ImageFilter, ImageOps

LOG = logging.getLogger('media_guard.trs.ocr62714')
_MAX_BYTES=4_000_000
_MAX_PIXELS=8_000_000

async def _run(args, blob=b'', timeout=7):
    proc=await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
    try:
        out,_=await asyncio.wait_for(proc.communicate(blob), timeout)
        return out if proc.returncode==0 else b''
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        return b''

async def langs_available():
    if not shutil.which('tesseract'):
        return []
    try:
        out=await _run(['tesseract','--list-langs'],timeout=4)
        return sorted(set(re.findall(r'^[a-z]{3}(?:_[a-zA-Z]+)?$',out.decode('utf8','replace'),re.M)))
    except (OSError, ValueError):
        return []

def languages(installed):
    requested=os.getenv('TRS_OCR_LANGS','rus+eng').lower().split('+')
    chosen=[v for v in requested if v in installed]
    if not chosen:
        chosen=[v for v in ('rus','eng') if v in installed]
    return '+'.join(chosen)

def variants(raw):
    """Safely create 3 variants, including high-contrast text on meme screenshots."""
    with Image.open(io.BytesIO(raw)) as original:
        if original.width*original.height>_MAX_PIXELS:
            return []
        im=ImageOps.exif_transpose(original).convert('RGB')
    new_w=min(2200,max(900,im.width*2))
    if new_w!=im.width:
        new_h=max(1,round(im.height*new_w/im.width))
        if new_w*new_h<=9_000_000:
            im=im.resize((new_w,new_h),Image.Resampling.LANCZOS)
    gray=ImageOps.autocontrast(ImageOps.grayscale(im))
    enhanced=ImageEnhance.Contrast(gray).enhance(1.65)
    sharp=enhanced.filter(ImageFilter.UnsharpMask(radius=1.1,percent=145,threshold=3))
    high=sharp.point(lambda v: 255 if v>=148 else 0)
    outputs=[]
    for v in (gray,sharp,high):
        buf=io.BytesIO(); v.save(buf,'PNG',optimize=True); outputs.append(buf.getvalue())
    return outputs

async def _get_media(bot, item):
    if item is None:
        return b''
    if (getattr(item,'file_size',0) or 0)>_MAX_BYTES:
        return b''
    async with asyncio.timeout(13):
        media=await bot.get_file(item.file_id)
        out=bytes(await media.download_as_bytearray())
    return out if len(out)<=_MAX_BYTES else b''

async def _video_collage(raw):
    if not shutil.which('ffmpeg'):return b''
    # Multiple frames in ONE bounded ffmpeg invocation, useful when subtitles change.
    vf='fps=1/1.4,scale=640:-2:flags=lanczos,tile=2x2:nb_frames=4:padding=8:margin=8'
    return await _run(['ffmpeg','-nostdin','-hide_banner','-loglevel','error',
        '-i','pipe:0','-an','-vf',vf,'-frames:v','1','-f','image2pipe','-vcodec','png','pipe:1'],raw,timeout=9)

async def _ocr(raw,lang):
    outputs=[]
    try:
        frames=await asyncio.to_thread(variants,raw)
    except (OSError,ValueError):
        return ''
    for v in frames[:3]:
        for psm in ('6','11'):
            out=await _run(['tesseract','stdin','stdout','-l',lang,'--psm',psm],v,timeout=5)
            if out:
                text=out.decode('utf8','replace')[:4000].strip()
                if text and any(c.isalpha() for c in text):
                    outputs.append(text)
        if outputs:
            break
    if not outputs:
        return ''
    # Prefer more alphabetic content while avoiding highly noisy OCR.
    def score(text):
        chars=sum(c.isalpha() for c in text)
        words=len(text.split())
        return chars+min(words,60)*2-len(text)*.03
    return max(outputs,key=score)[:8000]

async def extract_reply_text(message,bot):
    reply=getattr(message,'reply_to_message',None)
    if not reply:return ''
    text=getattr(reply,'text',None) or getattr(reply,'caption',None)
    if text:return text
    sticker=getattr(reply,'sticker',None)
    photo=getattr(reply,'photo',None)
    if not sticker and not photo:return ''
    if not shutil.which('tesseract'):
        LOG.info('TRS OCR unavailable: install tesseract-ocr and language packs')
        return ''
    installed=await langs_available()
    lang=languages(installed)
    if not lang:
        LOG.warning('TRS OCR language packs missing (install tesseract-ocr-rus and tesseract-ocr-eng)')
        return ''
    item=sticker if sticker else photo[-1]
    # For TGS animated stickers the thumbnail is an actual preview; never treat
    # compressed vector data as a raster image. A full renderer is optional.
    if sticker and getattr(sticker,'is_animated',False):
        item=(getattr(sticker,'thumbnail',None) or getattr(sticker,'thumb',None))
        if not item:
            LOG.debug('TGS sticker has no raster thumbnail; OCR not possible')
            return ''
    try:
        raw=await _get_media(bot,item)
        if not raw:return ''
        if sticker and getattr(sticker,'is_video',False):
            raw=await _video_collage(raw)
        if not raw:return ''
        return await _ocr(raw,lang)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        LOG.info('TRS OCR gracefully skipped: %s',type(exc).__name__)
        return ''
