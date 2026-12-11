"""Single-use, short-lived group-to-DM video upload grants.

Tokens are bound to a Telegram user and one configured group. The grant is
volatile by design: restarts expire unclaimed uploads, not authorization.
"""
from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class UploadGrant:
    user_id: int
    chat_id: int
    expires: float


class UploadInbox:
    def __init__(self, *, ttl=900, capacity=48):
        self.ttl = ttl
        self.capacity = capacity
        self._pending: dict[str, UploadGrant] = {}

    def _purge(self):
        now = time.monotonic()
        for key, value in tuple(self._pending.items()):
            if value.expires <= now:
                self._pending.pop(key, None)

    def create(self, user_id: int, chat_id: int) -> str:
        self._purge()
        # Do not allow one user to accumulate an unlimited number of grants.
        for key, value in tuple(self._pending.items()):
            if value.user_id == user_id:
                self._pending.pop(key, None)
        if len(self._pending) >= self.capacity:
            raise ValueError('Too many pending upload requests. Try again later.')
        token = secrets.token_urlsafe(18)
        self._pending[token] = UploadGrant(user_id, chat_id, time.monotonic() + self.ttl)
        return token

    def get(self, token: str, user_id: int) -> UploadGrant | None:
        self._purge()
        grant = self._pending.get(token)
        return grant if grant and grant.user_id == user_id else None

    def consume(self, token: str, user_id: int) -> UploadGrant | None:
        grant = self.get(token, user_id)
        if grant:
            self._pending.pop(token, None)
        return grant


def validate_mp4_info(media, *, max_bytes=None):
    """Validate user-submitted MP4 metadata before MTProto transfer."""
    if media is None:
        raise ValueError('Send one MP4 as a Telegram video or as an MP4 document.')
    if max_bytes is None:
        from .mtproto_upload import upload_limit_bytes
        max_bytes = upload_limit_bytes()
    size = getattr(media, 'file_size', None)
    if size is None or not 0 < size <= max_bytes:
        raise ValueError(f'MP4 must have a known size and be no larger than {max_bytes // (1024 * 1024)} MB.')
    filename = str(getattr(media, 'file_name', '') or '')
    mime = str(getattr(media, 'mime_type', '') or '').lower()
    # Video messages may not expose either attribute; ffprobe validates bytes later.
    if filename and not filename.lower().endswith('.mp4'):
        raise ValueError('Send a genuine .mp4 file, not a different file extension.')
    if mime and mime not in ('video/mp4', 'application/octet-stream'):
        raise ValueError('Only MP4 videos are supported in /screen upload.')
    if getattr(media, 'file_unique_id', None) is None:
        raise ValueError('Telegram did not provide an identifiable media file.')
    return size


def valid_upload_file(path: Path, data_dir: Path) -> bool:
    try:
        file = path.resolve(strict=True)
        root = data_dir.resolve(strict=True)
        return (file.is_file() and not file.is_symlink() and file.is_relative_to(root)
                and file.name == 'uploaded.mp4'
                and file.parent.name.startswith('screen_inbox_')
                and file.stat().st_size > 0)
    except (OSError, ValueError):
        return False
