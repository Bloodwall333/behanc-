"""MediaGuard v6.20.0: secure fair coin flips with animated coin video stickers.

Coin result is sampled with secrets.randbelow(2), never derived from local clock,
user ID, animation, or PRNG state. The selected sticker is uploaded on first use;
Telegram's returned file_id is reused to keep subsequent sends low-latency.

Rendered with 60 FPS masters and Telegram-compatible 30 FPS VP9 exports.
Each 2.5-second clip (HEADS=cara, TAILS=coroa) finishes on the result face; re-render with tools/render_coin.py.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path

LOGGER = logging.getLogger('media_guard.coin')
ASSETS = Path(__file__).resolve().parent / 'assets' / 'coin'
STICKERS = {
    'cara': ASSETS / 'cara.webm',
    'coroa': ASSETS / 'coroa.webm',
}
CACHE_FILENAME = 'coin_stickers_cache_v618.json' # retains existing cache location; hashes invalidate old media
MAX_ASSET = 256 * 1024



def choose_side() -> str:
    """Sorteio independente e criptograficamente seguro."""
    import secrets
    return ("cara", "coroa")[secrets.randbelow(2)]


def _hash(path: Path) -> str:
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def validate_stickers() -> dict[str, str]:
    result = {}
    for side, path in STICKERS.items():
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(f'Coin video sticker missing: {side}')
        size = path.stat().st_size
        if not 0 < size <= MAX_ASSET:
            raise ValueError(f'Coin video sticker outside Telegram 256 KB limit: {side}')
        result[side] = _hash(path)
    return result


class CoinStickerEngine:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.file = self.data_dir / CACHE_FILENAME
        self.asset_hash = validate_stickers()
        self.cache = self._load()
        self.locks = {side: asyncio.Lock() for side in STICKERS}

    def _load(self) -> dict[str, str]:
        try:
            raw = json.loads(self.file.read_text(encoding='utf-8'))
            if raw.get('version') != 1:
                return {}
            items = raw.get('stickers', {})
            return {
                side: item['file_id']
                for side, item in items.items()
                if side in STICKERS
                and isinstance(item, dict)
                and item.get('sha256') == self.asset_hash[side]
                and isinstance(item.get('file_id'), str)
                and 10 <= len(item['file_id']) <= 1024
                and re.fullmatch(r'[\w\-=]+', item['file_id'])
            }
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return {}

    def _save(self):
        # Cache is an optimization only; disk errors must never break a flip.
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            if self.file.is_symlink():
                return
            record = {
                'version': 1,
                'stickers': {
                    side: {'file_id': token, 'sha256': self.asset_hash[side]}
                    for side, token in self.cache.items()
                    if side in STICKERS
                },
            }
            target = self.file.with_suffix('.tmp')
            if target.is_symlink():
                return
            target.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
            os.chmod(target, 0o600)
            os.replace(target, self.file)
        except OSError as exc:
            LOGGER.warning('Coin sticker cache could not be saved: %s', type(exc).__name__)

    async def send(self, bot, chat_id: int, message_thread_id: int | None = None) -> str:
        """Send one sticker to its proper chat/topic. Returns side for diagnostics."""
        from telegram.error import BadRequest

        side = choose_side()
        args = {'chat_id': chat_id}
        if message_thread_id is not None:
            args['message_thread_id'] = message_thread_id

        async with self.locks[side]:
            cached = self.cache.get(side)
            if cached:
                try:
                    await bot.send_sticker(sticker=cached, **args)
                    return side
                except BadRequest as exc:
                    # Only retry a genuine obsolete/bad file ID; preserve all
                    # other Telegram errors (permission, group, topic, etc.).
                    reason = str(exc).lower()
                    if not any(word in reason for word in (
                        'file_id', 'file id', 'wrong file identifier',
                        'file reference', 'sticker_invalid', 'wrong sticker',
                    )):
                        raise
                    LOGGER.warning('Coin sticker file_id invalidated; uploading again: %s', side)
                    self.cache.pop(side, None)
                    self._save()

            # First use is an upload; keep a file descriptor alive until send finishes.
            with STICKERS[side].open('rb') as file:
                result = await bot.send_sticker(sticker=file, **args)
            sticker = getattr(result, 'sticker', None)
            file_id = getattr(sticker, 'file_id', None)
            if isinstance(file_id, str) and file_id:
                self.cache[side] = file_id
                self._save()
            return side
