"""Local persistent, administrator-controlled image for /w only.

This cover is independent of Telegraph's /xpcover and of the /screen banner.
"""
from __future__ import annotations
import asyncio
import io
import os
import tempfile
from pathlib import Path
from PIL import Image, ImageOps
from .xp_cover_manager import verify_cover

W_COVER_ADMIN_ID = int(os.getenv('OWNER_ID', '0') or 0)  # set in .env


def cover_path(base, chat_id):
    return Path(base) / 'xp' / 'w_covers' / (str(int(chat_id)) + '.jpg')


def load_w_cover(base, chat_id):
    path = cover_path(base, chat_id)
    if not path.is_file():
        return None
    if path.stat().st_size > 1_700_000:
        return None
    return path.read_bytes()


def _encode_cover(body):
    with Image.open(io.BytesIO(body)) as original:
        if original.width * original.height > 12_000_000:
            raise ValueError('image pixel count exceeds the safe limit')
        image = ImageOps.exif_transpose(original).convert('RGB')
        image = ImageOps.fit(image, (1300, 300), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, 'JPEG', quality=87, optimize=True)
        return output.getvalue()


def _write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.wcover-', suffix='.jpg', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


async def save_w_cover(service, chat_id, url):
    # Existing project's safe_link and fetcher validate public URLs and images.
    # Do not accept intermediary ibb.co pages or private-network destinations.
    safe = await verify_cover(service, url)
    body, _, status = await service.web.bytes(safe, limit=3_000_000)
    if status != 200 or len(body) > 3_000_000:
        raise ValueError('image download failed')
    validated = await asyncio.to_thread(_encode_cover, body)
    await asyncio.to_thread(_write_atomic, cover_path(service.config.data_dir, chat_id), validated)
    return cover_path(service.config.data_dir, chat_id)


async def remove_w_cover(service, chat_id):
    await asyncio.to_thread(cover_path(service.config.data_dir, chat_id).unlink, missing_ok=True)
