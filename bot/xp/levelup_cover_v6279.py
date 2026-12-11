"""Persistent administrator-configured background layer for XP level-up notices."""
from __future__ import annotations
import asyncio
import io
import os
import tempfile
from pathlib import Path
from PIL import Image, ImageOps
from .xp_cover_manager import verify_cover

def cover_path(base, chat_id):
    return Path(base) / 'xp' / 'levelup_covers' / (str(int(chat_id)) + '.jpg')

def load_levelup_cover(base, chat_id):
    path = cover_path(base, chat_id)
    if not path.is_file():
        return None
    try:
        if path.stat().st_size > 2_200_000:
            return None
    except OSError:
        return None
    return path.read_bytes()

def _encode_cover(body):
    with Image.open(io.BytesIO(body)) as original:
        if original.width * original.height > 15_000_000:
            raise ValueError('image pixel count exceeds the safe limit')
        image = ImageOps.exif_transpose(original).convert('RGB')
        image = ImageOps.fit(image, (1600, 900), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, 'JPEG', quality=88, optimize=True)
        return out.getvalue()

def _write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.xplvcover-', suffix='.jpg', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

async def save_levelup_cover(service, chat_id, url):
    safe = await verify_cover(service, url)
    body, _, status = await service.web.bytes(safe, limit=4_000_000)
    if status != 200 or len(body) > 4_000_000:
        raise ValueError('image download failed')
    encoded = await asyncio.to_thread(_encode_cover, body)
    await asyncio.to_thread(_write_atomic, cover_path(service.config.data_dir, chat_id), encoded)
    return cover_path(service.config.data_dir, chat_id)

async def remove_levelup_cover(service, chat_id):
    await asyncio.to_thread(cover_path(service.config.data_dir, chat_id).unlink, missing_ok=True)
