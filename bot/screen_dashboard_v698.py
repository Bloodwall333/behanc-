"""Bounded screen status publisher: one compact Telegram card + one Telegraph page.

The broadcaster never depends on the success of these presentation updates.
A two-second edit *attempt* is not proof of remote refresh: Telegraph can
rate-limit, delay or cache edited pages. Errors trigger exponential cooldown.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import io
import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .link_media import safe_link, time_label

LOG = logging.getLogger('media_guard.screen_dashboard')


def is_photo(data: bytes) -> bool:
    return (data.startswith(b'\xff\xd8\xff') or
            data.startswith(b'\x89PNG\r\n\x1a\n'))


def screen_nodes(title: str, detail: str, timestamp: str, cover_url: str = '') -> list[dict]:
    """Telegraph article: first image is the banner, never a Telegram photo.

    ``cover_url`` is a validated HTTPS image that was previously downloaded and
    verified via /screencover. It is NOT the incoming media/share URL.
    """
    title = title[:140] or 'Screen broadcast'
    detail = re.sub(r'https?://[^\s<>]+', '[URL omitted]', detail)[:4200]
    content = []
    if cover_url:
        content.append({'tag': 'figure', 'children': [
            {'tag': 'img', 'attrs': {'src': cover_url}}]})
    content.extend([
        {'tag': 'h3', 'children': ['MediaGuard | Screen monitoring']},
        {'tag': 'p', 'children': [title]},
        {'tag': 'p', 'children': ['Last update: ' + timestamp + ' UTC']},
        {'tag': 'pre', 'children': [detail or 'Preparing the media stream.']},
        {'tag': 'p', 'children': ['Bot API latency is not a WebRTC round-trip measurement.']},
    ])
    return content


# PARTIAL (some items failed) is as final as ENDED; it used to leave the card on "live".
FINAL_STATES = ('SCREEN | FAILED', 'SCREEN | ENDED', 'SCREEN | STOPPED', 'SCREEN | PARTIAL')


class ScreenDashboard:
    def __init__(self, service):
        self.service = service
        self.folder = Path(service.config.data_dir) / 'screen_dashboard'
        self.cover_file = self.folder / 'cover.jpg'
        self.settings_file = self.folder / 'cover.json'
        self.account_file = self.folder / 'telegraph_account.json'
        self.research_account = Path(service.config.data_dir) / 'research_hub' / 'telegraph_account.json'
        self.url = ''
        self._page = ''
        self._token = ''
        self._background = None
        self._client = None
        self._last_error = ''
        self._last_success = 0.0
        self._cooldown_until = 0.0
        self._failed = 0
        self._disabled = False
        self._lock = asyncio.Lock()
        self._notice = None
        self._detail = 'Preparing the stream.'
        self._last_card_at = 0.0
        try:
            if self.settings_file.is_file() and self.cover_file.is_file():
                saved = json.loads(self.settings_file.read_text(encoding='utf-8'))
                self.url = safe_link(saved.get('url', ''))
                if not is_photo(self.cover_file.read_bytes()[:24]):
                    self.url = ''
        except (OSError, ValueError, TypeError, UnicodeError):
            self.url = ''

    def cover_status(self):
        if not self.url:
            return 'Screen · cover not set\nUse /screencover HTTPS_IMAGE_URL.'
        return 'Screen · cover configured\nThe image will be used inside the Telegraph page and its link preview.'

    @staticmethod
    def _save_atomic(path: Path, content: bytes):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.screen-', dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)

    async def configure_cover(self, value):
        if value.lower() in ('off', 'remove', 'clear'):
            async with self._lock:
                self.url = ''
                self.cover_file.unlink(missing_ok=True)
                self.settings_file.unlink(missing_ok=True)
            return 'Screen · cover removed'
        url = safe_link(value)
        # The app's HTTPS downloader validates every redirect and destination.
        try:
            async with asyncio.timeout(20):
                body, _, status = await self.service.web.bytes(url, limit=4_000_000)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise ValueError('Unable to retrieve the public HTTPS photo.') from exc
        if status != 200 or not 64 <= len(body) <= 4_000_000 or not is_photo(body):
            raise ValueError('The URL must return a JPEG or PNG photo under 4 MB.')
        async with self._lock:
            await asyncio.to_thread(self._save_atomic, self.cover_file, body)
            await asyncio.to_thread(self._save_atomic, self.settings_file,
                                    json.dumps({'url': url}).encode('utf-8'))
            self.url = url
        return 'Screen · cover saved\nThe image will be embedded in the next Telegraph report. No photo message will be sent.'

    def _cover_data(self):
        if not self.url:
            return None
        try:
            data = self.cover_file.read_bytes()
            if 64 <= len(data) <= 4_000_000 and is_photo(data):
                return data
        except OSError:
            return None
        return None

    async def wrap_notice(self, message, screen):
        """Retain the original Telegram text message; never upload a photo.

        After the Telegraph article exists, edit this *same* message with a
        large link preview. Telegram controls the actual preview rendering.
        """
        self._page = ''
        self._last_error = ''
        self._last_success = 0.0
        self._cooldown_until = 0.0
        self._failed = 0
        self._disabled = False
        self._detail = 'Preparing the stream.'
        self._last_card_at = 0.0
        self._screen_ref = screen  # MG6274_FINAL_REPORT
        self._notice = CompactScreenNotice(message, self, screen)
        return self._notice

    def _caption(self, screen, raw: str):
        from .xp.screen_ui import compose_screen_caption
        return compose_screen_caption(screen, raw, self._page, self._disabled)

    def start(self, screen):
        if self._background is None or self._background.done():
            self._background = asyncio.create_task(self._publisher_loop(screen), name='screen_telegraph_refresh')

    async def stop(self):
        task, self._background = self._background, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # Final Telegraph publication is best-effort and bounded. The report
        # must outlive failed streams; no extra voice or FFmpeg operations.
        screen = getattr(self, '_screen_ref', None)
        if screen is not None and self._notice is not None:
            status = str(getattr(self, '_detail', ''))
            if status.startswith(FINAL_STATES):
                if not self._disabled and time.monotonic() >= self._cooldown_until:
                    try:
                        await asyncio.wait_for(self._update_page(screen), timeout=7)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self._last_error = type(exc).__name__
                        LOG.warning('Final screen Telegraph report unavailable (%s)', type(exc).__name__)
                if not self._page:
                    self._disabled = True
                try:
                    await asyncio.wait_for(self._notice.refresh(force=True),timeout=6)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.warning('Final screen status could not refresh (%s)',type(exc).__name__)
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def _api(self, action, values):
        """Only talk to the official Telegraph API over the public-network transport."""
        import httpx
        from .network_safety import public_client
        # Reuse one checked TLS connection pool across two-second updates;
        # reconnect only after stop/restart instead of handshaking each tick.
        if self._client is None:
            self._client = public_client(timeout=httpx.Timeout(7.0, connect=4.0))
        response = await self._client.post('https://api.telegra.ph/' + action, data=values)
        try:
            payload = response.json()
        except (ValueError, UnicodeError):
            raise RuntimeError('Invalid Telegraph response') from None
        if response.status_code >= 400 or not isinstance(payload, dict) or not payload.get('ok'):
            error = str(payload.get('error') or '') if isinstance(payload, dict) else ''
            match = re.search(r'FLOOD_WAIT_(\d+)', error)
            if response.status_code == 429 or match or 'FLOOD' in error.upper():
                retry = response.headers.get('retry-after', '')
                delay = int(match.group(1)) if match else int(retry) if retry.isdigit() else 120
                raise TelegraphCooldown(max(10, min(delay, 3600)))
            if 'TOKEN_INVALID' in error.upper() or 'PAGE_ACCESS_DENIED' in error.upper():
                raise TelegraphPermanent('Telegraph authorization rejected')
            raise RuntimeError('Telegraph temporarily rejected the update')
        result = payload.get('result')
        if not isinstance(result, dict):
            raise RuntimeError('Telegraph returned invalid data')
        return result

    async def _access_token(self):
        if self._token:
            return self._token
        for env in ('SCREEN_TELEGRAPH_TOKEN', 'RESEARCH_TELEGRAPH_TOKEN'):
            value = os.getenv(env, '').strip()
            if re.fullmatch(r'[A-Za-z0-9_-]{20,256}', value):
                self._token = value
                return value
        for path in (self.account_file, self.research_account):
            try:
                if path.is_file():
                    value = json.loads(path.read_text(encoding='utf-8')).get('access_token', '')
                    if re.fullmatch(r'[A-Za-z0-9_-]{20,256}', value):
                        self._token = value
                        return value
            except (OSError, ValueError, UnicodeError, AttributeError):
                continue
        result = await self._api('createAccount', {'short_name': 'MediaGuardScreen',
                                                  'author_name': 'MediaGuard'})
        token = result.get('access_token', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,256}', token):
            raise TelegraphPermanent('Telegraph did not provide an account token')
        await asyncio.to_thread(self._save_atomic, self.account_file,
                                json.dumps({'access_token': token}).encode('utf-8'))
        self._token = token
        return token

    async def _update_page(self, screen):
        token = await self._access_token()
        # Live playback position must be sampled anew on every two-second
        # Telegraph tick, not copied from the slower Telegram caption edits.
        if getattr(screen, '_state', '') == 'live' and hasattr(screen, '_live_text'):
            detail = screen._live_text()
        else:
            detail = self._detail if self._detail.startswith(('SCREEN |', 'screen ·')) else screen.status()
        label = str(getattr(screen, '_title', '') or 'Live video')[:150]
        timestamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        nodes = screen_nodes(label, detail, timestamp, cover_url=self.url if self._cover_data() else '')
        content = json.dumps(nodes, ensure_ascii=False, separators=(',', ':'))
        name = 'MediaGuard | Screen monitoring'
        values = {'access_token': token, 'title': name, 'content': content,
                  'return_content': 'false'}
        if self._page:
            values['path'] = urlsplit(self._page).path.lstrip('/')
            await self._api('editPage', values)
        else:
            values['author_name'] = 'MediaGuard'
            result = await self._api('createPage', values)
            page = result.get('url', '')
            if urlsplit(page).hostname != 'telegra.ph':
                raise RuntimeError('Telegraph did not return a valid page URL')
            self._page = page
        self._last_success = time.monotonic()
        self._failed = 0
        self._last_error = ''

    async def _publisher_loop(self, screen):
        # Two seconds is the target update interval, not guaranteed transport SLA.
        try:
            while True:
                if not getattr(screen, 'busy', False) and getattr(screen, '_state', '') == 'idle':
                    break
                now = time.monotonic()
                if now >= self._cooldown_until and not self._disabled:
                    try:
                        await asyncio.wait_for(self._update_page(screen), timeout=9)
                        if self._notice is not None:
                            await self._notice.refresh(force=not bool(self._last_card_at))
                    except asyncio.CancelledError:
                        raise
                    except TelegraphCooldown as exc:
                        self._failed += 1
                        self._cooldown_until = time.monotonic() + exc.seconds
                        self._last_error = 'provider_rate_limited'
                        LOG.warning('Telegraph screen updates paused for %ds', exc.seconds)
                    except TelegraphPermanent:
                        self._disabled = True
                        self._last_error = 'authorization'
                        LOG.warning('Telegraph screen updates disabled: credentials rejected')
                    except Exception as exc:
                        self._failed += 1
                        self._last_error = type(exc).__name__
                        self._cooldown_until = time.monotonic() + min(120, 2 ** min(7, self._failed))
                        LOG.warning('Telegraph screen refresh failed (%s)', type(exc).__name__)
                await asyncio.sleep(8)
        except asyncio.CancelledError:
            raise


class TelegraphCooldown(Exception):
    def __init__(self, seconds):
        self.seconds = seconds
        super().__init__('provider cooldown')


class TelegraphPermanent(Exception):
    pass


class CompactScreenNotice:
    """Compatibility wrapper: status updates become text + Telegraph preview.

    The original message is always text. No ``send_photo`` or photo caption is
    used. Link previews can be cached or disabled by Telegram independently.
    """
    def __init__(self, message, dashboard: ScreenDashboard, screen):
        self.message = message
        self.dashboard = dashboard
        self.screen = screen
        self.last_caption = ''
        self.last_preview_url = ''
        self.lock = asyncio.Lock()

    async def refresh(self, *, force=False):
        caption = self.dashboard._caption(self.screen, self.dashboard._detail)
        url = self.dashboard._page
        if caption == self.last_caption and url == self.last_preview_url and not force:
            return
        if not force and time.monotonic() - self.dashboard._last_card_at < (2.5 if 'downloading' in self.dashboard._detail.lower().split('\n', 1)[0] else 6):
            return
        async with self.lock:
            # The page MUST be created with the cover already inside it before
            # Telegram is asked to generate its link preview.
            try:
                if url:
                    try:
                        from telegram import LinkPreviewOptions
                        preview = LinkPreviewOptions(
                            is_disabled=False, url=url,
                            prefer_large_media=True, show_above_text=True)
                        await self.message.edit_text(
                            caption, parse_mode='HTML', link_preview_options=preview)
                    except Exception as preview_exc:
                        if 'not modified' in str(preview_exc).lower():
                            return
                        # If the Bot API rejects preview options or cannot
                        # generate the thumbnail, preserve the report link.
                        LOG.debug('Large preview unavailable (%s); using native link preview',
                                  type(preview_exc).__name__)
                        await self.message.edit_text(
                            caption, parse_mode='HTML', disable_web_page_preview=False)
                else:
                    await self.message.edit_text(
                        caption, parse_mode='HTML', disable_web_page_preview=True)
            except Exception as exc:
                if 'not modified' not in str(exc).lower():
                    LOG.debug('Screen Telegraph preview refresh failed (%s)', type(exc).__name__)
                # Only a definitive edit rejection allows one replacement.
                # Network timeouts remain ambiguous: NEVER send a duplicate.
                reason = str(exc).lower()
                if type(exc).__name__ == 'BadRequest' and any(
                        code in reason for code in ('message to edit not found',
                        'message not found', 'message_id_invalid')):
                    bot = self.message.get_bot() if hasattr(self.message, 'get_bot') else None
                    if bot is not None:
                        opts = {'chat_id': self.message.chat_id, 'text': caption, 'parse_mode': 'HTML'}
                        thread = getattr(self.message, 'message_thread_id', None)
                        if thread is not None and thread != 1:
                            opts['message_thread_id'] = thread
                        if url:
                            from telegram import LinkPreviewOptions
                            opts['link_preview_options'] = LinkPreviewOptions(
                                url=url, is_disabled=False, prefer_large_media=True,
                                show_above_text=True)
                        try:
                            fresh = await bot.send_message(**opts)
                        except Exception as replacement_exc:
                            LOG.warning('Screen status replacement failed (%s)',
                                        type(replacement_exc).__name__)
                        else:
                            self.message = fresh
                            self.last_caption = caption
                            self.last_preview_url = url
                            self.dashboard._last_card_at = time.monotonic()
                            return
                return
            self.last_caption = caption
            self.last_preview_url = url
            self.dashboard._last_card_at = time.monotonic()

    async def edit_text(self, text, *args, **kwargs):
        self.dashboard._detail = str(text)[:5500]
        return await self.refresh(force=any(x in str(text) for x in
                                  FINAL_STATES))
