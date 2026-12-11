"""Bounded public MEGA file/folder access through an optional isolated Node bridge.

A share-link key stays on the child stdin rather than in command-line arguments.
Only supported public video and picture metadata is listed, one transfer at a time.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import time
from pathlib import Path
from urllib.parse import urlsplit

from .network_safety import child_environment
from .link_media import LinkMediaError


class MegaUnavailable(LinkMediaError):
    """Sanitized public-share failure with an actionable category."""

    def __init__(self, message, code="UPSTREAM"):
        self.code = code if code in {"DEPENDENCY", "INVALID_LINK", "INVALID_KEY", "QUOTA",
                                     "RATE_LIMIT", "NETWORK", "NOT_FOUND", "INCOMPLETE",
                                     "LIMIT", "UNSUPPORTED", "UPSTREAM"} else "UPSTREAM"
        super().__init__(str(message)[:220])

    @property
    def global_failure(self):
        return self.code in {"QUOTA", "RATE_LIMIT", "NETWORK", "DEPENDENCY"}



def is_mega_folder_url(url: str) -> bool:
    parts = urlsplit(url)
    return is_mega_url(url) and (parts.path.startswith('/folder/') or parts.fragment.startswith('F!'))


def is_mega_url(url: str) -> bool:
    host = (urlsplit(url).hostname or '').lower()
    return host in ('mega.nz', 'mega.co.nz')


class MegaMedia:
    def __init__(self, max_bytes: int, max_items: int):
        self.max_bytes = max_bytes
        self.max_items = max_items
        self.bridge = Path(__file__).with_name('mega_bridge.cjs')

    async def _run(self, payload, timeout, notify=None):
        from .link_media import LinkMediaError
        node = shutil.which('node')
        if not node:
            raise LinkMediaError('MEGA support needs Node.js. Install nodejs and run npm install --omit=dev in the project.')
        process = await asyncio.create_subprocess_exec(
            node, str(self.bridge), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, cwd=str(self.bridge.parent.parent), limit=350_000,
            env=child_environment())
        result = None
        recent = ''
        failure_code = 'UPSTREAM'
        try:
            process.stdin.write(json.dumps(payload).encode('utf-8'))
            await process.stdin.drain()
            process.stdin.close()
            deadline = asyncio.get_running_loop().time() + timeout
            last_progress = asyncio.get_running_loop().time()
            while True:
                now = asyncio.get_running_loop().time()
                if now >= deadline or now - last_progress > 175:
                    raise MegaUnavailable('MEGA request timed out without sufficient progress.', 'NETWORK')
                try:
                    line = await asyncio.wait_for(process.stdout.readline(), timeout=min(8, deadline-now))
                except asyncio.TimeoutError:
                    continue
                if not line:
                    break
                if len(line) > (320_000 if payload.get('op') == 'tree' else 20_000):
                    raise LinkMediaError('Invalid MEGA worker output.')
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                stage = event.get('stage')
                if stage == 'result':
                    result = event
                    last_progress = now
                elif stage == 'error':
                    recent = str(event.get('message') or '')[:220]
                    failure_code = str(event.get('code') or 'UPSTREAM')
                elif stage == 'heartbeat':
                    # Heartbeats prove the worker is alive; absolute deadline still applies.
                    last_progress = now
                elif stage == 'retry':
                    last_progress = now
                    if notify:
                        await notify({'stage':'retry', 'reason':event.get('reason'),
                                      'attempt':event.get('attempt')})
                elif stage == 'downloading':
                    last_progress = now
                    if notify:
                        await notify(event)
            try:
                stderr = await asyncio.wait_for(process.stderr.read(1024), 3)
            except asyncio.TimeoutError:
                stderr = b''
            code = await asyncio.wait_for(process.wait(), 5)
            if code or result is None:
                # Do not echo original URLs, encrypted share keys or child diagnostics.
                if not recent and stderr:
                    recent = 'The MEGA transfer failed; check that the share is public and accessible.'
                raise MegaUnavailable(recent or 'Public MEGA link could not be opened.', failure_code)
            return result
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()

    async def tree(self, url):
        from .link_media import safe_link
        safe_link(url)
        if not is_mega_folder_url(url):
            raise LinkMediaError('This is not a MEGA folder share.')
        result = await self._run({'op':'tree', 'url':url}, timeout=115)
        return {'nodes':result.get('nodes', [])}

    async def list(self, url, *, selection=None):
        from .link_media import LinkMediaError, safe_link
        safe_link(url)
        if not is_mega_url(url):
            raise LinkMediaError('Not a public MEGA URL.')
        result = await self._run({'op':'list', 'url':url, 'limit':self.max_items, 'max_bytes':self.max_bytes, 'selection':selection}, timeout=115)
        return result['items'], result.get('truncated', False)

    async def download(self, url, index, folder, notify, *, item_id=None):
        from .link_media import LinkMediaError, MediaResult, safe_link
        safe_link(url)
        folder = Path(folder).resolve()
        result = await self._run({
            'op':'download', 'url':url, 'index':index,
            'folder':str(folder), 'max_bytes':self.max_bytes,
            'item_id':item_id,
            'connections': max(1, min(4, int(os.environ.get('MEGA_CONNECTIONS', '4')))),
        }, timeout=min(1800, max(540, self.max_bytes // (400 * 1024))), notify=notify)
        path = Path(result['path']).resolve()
        if not path.is_relative_to(folder) or not path.is_file() or path.is_symlink():
            raise LinkMediaError('MEGA adapter returned an unsafe file path.')
        size = path.stat().st_size
        if not 0 < size <= self.max_bytes:
            path.unlink(missing_ok=True)
            raise LinkMediaError('MEGA video exceeds the configured size limit.')
        ext = path.suffix.lower()
        kind = ('animation' if ext == '.gif' else 'photo' if ext in
                ('.jpg', '.jpeg', '.png', '.webp') else 'video')
        photo_limit = max(2, min(40, int(os.getenv('SCREEN_PHOTO_MAX_MB', '20')))) * 1024 * 1024
        if kind != 'video' and size > photo_limit:
            path.unlink(missing_ok=True)
            raise LinkMediaError('MEGA picture exceeds the configured safe image limit.')
        return MediaResult(path, kind, str(result.get('title') or 'MEGA media')[:170], url, size)
