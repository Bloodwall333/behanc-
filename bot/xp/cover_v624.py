"""Validated, atomic XP header and level banners; owner-only mutation in controller.

Stored outside the source tree in data_dir/xp/podium_v624 to survive updates.
Links must be direct HTTPS image URLs, guarded by the project's safe_link.
"""
from __future__ import annotations
import asyncio
import io
from pathlib import Path
from PIL import Image, ImageOps, UnidentifiedImageError
from urllib.parse import urlsplit
from .w_cover import _write_atomic
from ..link_media import safe_link

MAX_BYTES = 3_000_000
MAX_PIXELS = 16_000_000


def _dir(root) -> Path:
    return Path(root) / 'xp' / 'podium_v624'


def _path(root, *, kind: str, chat_id: int | None = None, user_id: int | None = None) -> Path:
    base = _dir(root)
    if kind == 'logo':
        return base / 'top3_logo.png'
    if kind == 'all':
        return base / 'level_global.jpg'
    if kind == 'member' and chat_id is not None and user_id is not None:
        return base / 'members' / str(int(chat_id)) / f'{int(user_id)}.jpg'
    raise ValueError('Invalid image scope')


def load_cover(root, *, kind: str, chat_id=None, user_id=None) -> bytes | None:
    paths = [_path(root, kind=kind, chat_id=chat_id, user_id=user_id)]
    if kind == 'member':
        paths.append(_path(root, kind='all'))
    for path in paths:
        try:
            if not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= 2_000_000:
                return path.read_bytes()
        except OSError:
            pass
    return None


def has_cover(root, *, kind: str, chat_id=None, user_id=None) -> bool:
    path = _path(root, kind=kind, chat_id=chat_id, user_id=user_id)
    return path.is_file() and not path.is_symlink() and path.stat().st_size > 0


def _encode(data: bytes, kind: str) -> bytes:
    if not 100 <= len(data) <= MAX_BYTES:
        raise ValueError('Image size outside allowed range')
    try:
        with Image.open(io.BytesIO(data)) as src:
            if src.format not in {'JPEG', 'PNG', 'WEBP'} or src.width * src.height > MAX_PIXELS:
                raise ValueError('Unsupported image or dimensions')
            if src.width < 200 or src.height < 120:
                raise ValueError('Image too small')
            image = ImageOps.exif_transpose(src)
            if kind == 'logo':
                image = image.convert('RGBA')
                image.thumbnail((600, 600), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                image.save(out, 'PNG', optimize=True)
            else:
                image = image.convert('RGB')
                if image.width / max(1, image.height) < 1.15:
                    raise ValueError('Use a rectangular landscape image for the level banner')
                image.thumbnail((1920, 1080), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                image.save(out, 'JPEG', quality=88, optimize=True)
            value = out.getvalue()
            if len(value) > 2_000_000:
                raise ValueError('Processed image too large')
            return value
    except (OSError, UnidentifiedImageError) as exc:
        raise ValueError('Invalid image file') from exc


async def change_cover(service, *, kind: str, url: str | None,
                       chat_id: int | None = None, user_id: int | None = None) -> bool:
    path = _path(service.config.data_dir, kind=kind, chat_id=chat_id, user_id=user_id)
    if url is None or url.casefold() in ('off', 'remove', 'clear'):
        if path.is_symlink():
            raise ValueError('Unsafe cover location')
        await asyncio.to_thread(path.unlink, missing_ok=True)
        return False
    guarded = safe_link(url)
    parsed = urlsplit(guarded)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.hostname == 'ibb.co':
        raise ValueError('Use a direct public HTTPS image link')
    raw, _, code = await service.web.bytes(guarded, limit=MAX_BYTES)
    if code != 200:
        raise ValueError('Unable to download the image')
    output = await asyncio.to_thread(_encode, raw, kind)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('Unsafe cover location')
    await asyncio.to_thread(_write_atomic, path, output)
    return True
