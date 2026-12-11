"""Owner-controlled ship-cover icon with alpha preservation."""
from __future__ import annotations
import asyncio, io, os, tempfile
from pathlib import Path
from PIL import Image, ImageOps
from .xp.w_cover import W_COVER_ADMIN_ID
from .xp.xp_cover_manager import verify_cover


def ship_cover_path(base, chat_id):
    return Path(base) / 'ship' / 'covers' / (str(int(chat_id)) + '.png')


def load_ship_cover(base, chat_id):
    path = ship_cover_path(base, chat_id)
    if not path.is_file():
        return None
    try:
        if 0 < path.stat().st_size <= 1_500_000:
            return path.read_bytes()
    except OSError:
        return None
    return None


def _encode_ship_cover(body):
    with Image.open(io.BytesIO(body)) as original:
        if original.width * original.height > 12_000_000:
            raise ValueError('image pixel count exceeds safe limit')
        image = ImageOps.exif_transpose(original)
        image.thumbnail((512, 512), Image.Resampling.LANCZOS)
        # preserve alpha when present for cleaner icon cutouts
        if image.mode not in ('RGBA', 'LA'):
            image = image.convert('RGBA')
        else:
            image = image.convert('RGBA')
        out = io.BytesIO()
        image.save(out, 'PNG', optimize=True)
        return out.getvalue()


def _write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.shipcover-', suffix='.png', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush(); os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


async def save_ship_cover(service, chat_id, url):
    safe = await verify_cover(service, url)
    body, _, status = await service.web.bytes(safe, limit=3_000_000)
    if status != 200 or len(body) > 3_000_000:
        raise ValueError('image download failed')
    encoded = await asyncio.to_thread(_encode_ship_cover, body)
    await asyncio.to_thread(_write_atomic, ship_cover_path(service.config.data_dir, chat_id), encoded)
    return ship_cover_path(service.config.data_dir, chat_id)


async def remove_ship_cover(service, chat_id):
    await asyncio.to_thread(ship_cover_path(service.config.data_dir, chat_id).unlink, missing_ok=True)
