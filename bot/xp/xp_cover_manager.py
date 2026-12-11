"""Validated direct HTTPS image cover for XP Telegraph, never a photo message."""
import io
import asyncio
from urllib.parse import urlsplit
from PIL import Image
from ..link_media import safe_link

async def verify_cover(service,url):
    url=safe_link(url)
    parts=urlsplit(url)
    if parts.hostname=='ibb.co':
        raise ValueError('use a direct i.ibb.co image URL, not an ibb.co page')
    if parts.scheme!='https':
        raise ValueError('https required')
    body,headers,status=await service.web.bytes(url,limit=3_000_000)
    if status!=200 or not 100<=len(body)<=3_000_000:
        raise ValueError('image unavailable or larger than 3 MB')
    try:
        await asyncio.to_thread(_be57_check_cover, body)
    except (OSError,ValueError) as exc:
        raise ValueError('invalid image') from exc
    return url


def _be57_check_cover(body):
    with Image.open(io.BytesIO(body)) as image:
        image.verify()
    with Image.open(io.BytesIO(body)) as image:
        if image.format not in ('PNG','JPEG','WEBP') or not 250<=image.width<=3000 or not 130<=image.height<=3000:
            raise ValueError('unsupported dimensions or image format')
