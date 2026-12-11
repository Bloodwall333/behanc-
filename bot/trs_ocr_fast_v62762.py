"""User-requested TRS OCR for photos and stickers. Never auto-scan group media.

The implementation is bounded, cached, fail-soft, and uses only an optional
local Tesseract binary (no OCR upload). Text translation still uses TRS Engine.
"""
from __future__ import annotations
import asyncio
from collections import OrderedDict
from io import BytesIO
import logging
import os
import shutil
import time

LOG=logging.getLogger('media_guard.trs_ocr_fast_v62762')
CACHE=OrderedDict()
SLOTS=asyncio.Semaphore(2)
AVAILABLE_LANGS=None


def _prepare(data:bytes):
    from PIL import Image, ImageOps, ImageEnhance
    with Image.open(BytesIO(data)) as im:
        if im.width*im.height>8_000_000: return b''
        im=ImageOps.exif_transpose(im).convert('RGB')
        # Tesseract expects legible text; small stickers need scaling.
        if max(im.size)<1250:
            factor=min(3, 1250/max(im.size))
            im=im.resize((int(im.width*factor),int(im.height*factor)),Image.Resampling.LANCZOS)
        im=ImageOps.autocontrast(ImageOps.grayscale(im))
        im=ImageOps.expand(im,border=14,fill='white')
        buf=BytesIO();im.save(buf,format='PNG');return buf.getvalue()


async def _langs():
    global AVAILABLE_LANGS
    if AVAILABLE_LANGS is not None:return AVAILABLE_LANGS
    try:
        proc=await asyncio.create_subprocess_exec('tesseract','--list-langs',stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.STDOUT)
        out,_=await asyncio.wait_for(proc.communicate(),timeout=3)
        AVAILABLE_LANGS=set(out.decode('utf8','replace').split())
    except (OSError,asyncio.TimeoutError):AVAILABLE_LANGS=set()
    return AVAILABLE_LANGS


async def _ocr(raw:bytes,sticker:bool):
    if not shutil.which('tesseract'):return ''
    img=await asyncio.wait_for(asyncio.to_thread(_prepare,raw),timeout=4)
    if not img:return ''
    available=await _langs()
    requested=[part.strip() for part in os.getenv('TRS_OCR_LANGS','por+eng+rus').split('+')]
    language='+'.join(x for x in requested if x in available)
    if not language:
        language='eng' if 'eng' in available else ('osd' if 'osd' in available else '')
    if not language:return ''
    # PSM 11 handles sparse text in photos, 6 handles compact sticker text.
    proc=await asyncio.create_subprocess_exec('tesseract','stdin','stdout','-l',language,'--psm','6' if sticker else '11',
        stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
    try:
        out,_=await asyncio.wait_for(proc.communicate(img),timeout=9)
    except asyncio.TimeoutError:
        proc.kill();await proc.communicate();return ''
    return out.decode('utf8','replace').strip()[:4000]


async def extract_reply_text(message, bot):
    reply=getattr(message,'reply_to_message',None)
    if reply is None:return ''
    base=(getattr(reply,'text',None) or getattr(reply,'caption',None) or '').strip()
    if getattr(reply,'text',None):return base
    sticker=getattr(reply,'sticker',None)
    photos=getattr(reply,'photo',None)
    if not sticker and not photos:return base
    if sticker and getattr(sticker,'is_animated',False):return base
    item=sticker if sticker else photos[-1]
    if (getattr(item,'file_size',None) or 0)>4_000_000:return base
    key=getattr(item,'file_unique_id',None) or getattr(item,'file_id','')
    cached=CACHE.get(key)
    if cached and cached[0]>time.monotonic():
        CACHE.move_to_end(key)
        extracted=cached[1]
        return '\n'.join(x for x in (base,extracted) if x)
    if not shutil.which('tesseract'):return base
    try:
        async with SLOTS, asyncio.timeout(16):
            file=await bot.get_file(item.file_id)
            raw=bytes(await file.download_as_bytearray())
            if len(raw)>4_000_000:return base
            if sticker and getattr(sticker,'is_video',False):
                if not shutil.which('ffmpeg'):return base
                proc=await asyncio.create_subprocess_exec('ffmpeg','-hide_banner','-loglevel','error','-i','pipe:0',
                    '-frames:v','1','-f','image2pipe','-vcodec','png','pipe:1',stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
                try:raw,_=await asyncio.wait_for(proc.communicate(raw),timeout=5)
                except asyncio.TimeoutError:
                    proc.kill();await proc.communicate();return base
                if len(raw)>4_000_000:return base
            extracted=await _ocr(raw,bool(sticker))
            CACHE[key]=(time.monotonic()+3600,extracted)
            CACHE.move_to_end(key)
            while len(CACHE)>128:CACHE.popitem(last=False)
            return '\n'.join(x for x in (base,extracted) if x)
    except asyncio.CancelledError:raise
    except Exception as exc:
        LOG.debug('TRS OCR skipped (%s)',type(exc).__name__)
        return base


def install(service):
    from .trs_v6277 import runtime
    runtime.extract_reply_text=extract_reply_text
    LOG.info('TRS OCR 62762 installed (user invoked only)')
