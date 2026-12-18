"""Shared verified covers and cheap cached image transforms for XP cards."""
from __future__ import annotations
import io
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageOps
from .w_cover import _write_atomic
from ..link_media import safe_link
from urllib.parse import urlsplit
import asyncio

KINDS={'xp','level','ranking','philosophy','admin'}

def cover_file(data_dir, chat_id, kind):
    if kind not in KINDS: raise ValueError('invalid cover kind')
    return Path(data_dir)/'xp'/'visual_covers'/str(int(chat_id))/(kind+'.jpg')

def get_cover(data_dir,chat_id,kind):
    p=cover_file(data_dir,chat_id,kind)
    try:
        if p.is_file() and 0<p.stat().st_size<2_000_000:
            return p.read_bytes()
    except OSError:
        pass
    # Existing /w owner banner remains the default for matching visual identity.
    if kind in {'xp','level','ranking'}:
        from .w_cover import load_w_cover
        return load_w_cover(data_dir,chat_id)
    return None

def get_cover_url(data_dir,chat_id,kind):
    path=cover_file(data_dir,chat_id,kind).with_suffix('.url')
    try:
        url=path.read_text().strip()
        if url.startswith('https://') and len(url)<1200:return url
    except OSError:pass
    return None

def _encode_visual_cover(data):
    with Image.open(io.BytesIO(data)) as source:
        if source.format not in ('PNG','JPEG','WEBP') or source.width*source.height>18_000_000:
            raise ValueError('Invalid image format or dimensions')
        if source.width<250 or source.height<130:
            raise ValueError('Image dimensions too small')
        frame=ImageOps.exif_transpose(source).convert('RGB')
        frame.thumbnail((1600,1000),Image.Resampling.LANCZOS)
        out=io.BytesIO()
        frame.save(out,'JPEG',quality=86,optimize=True)
        return out.getvalue()

async def set_cover(service,chat_id,kind,url):
    p=cover_file(service.config.data_dir,chat_id,kind)
    if url.casefold() in ('remove','off','clear'):
        await asyncio.to_thread(p.unlink,missing_ok=True)
        await asyncio.to_thread(p.with_suffix('.url').unlink,missing_ok=True)
        return False
    safe=safe_link(url)
    parts=urlsplit(safe)
    if parts.scheme!='https' or parts.hostname=='ibb.co':
        raise ValueError('Use a direct public HTTPS image URL')
    data,_,status=await service.web.bytes(safe,limit=3_000_000)
    if status!=200 or not 100<=len(data)<=3_000_000:raise ValueError('image unavailable or too large')
    encoded=await asyncio.to_thread(_encode_visual_cover,data)
    await asyncio.to_thread(_write_atomic,p,encoded)
    await asyncio.to_thread(_write_atomic,p.with_suffix('.url'),safe.encode('utf-8'))
    return True
