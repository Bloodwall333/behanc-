"""MG99 one pinned status message per active voice media session.

- /screen pins the existing Telegram screen notice and lets the dashboard edit it.
- /play uses one compact, throttled text message through a continuous playlist.
- At end/stop/crash, unpins *only the message this module pinned*.
- Failing pin operations never affect media. A startup reconciliation handles a
  stale pin from a previous bot process, without touching other admins' pins.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import time
from pathlib import Path
from html import escape

LOG = logging.getLogger('media_guard.mg99_pin')


def enabled():
    return os.getenv('MG99_SESSION_PIN', '1').strip().lower() not in ('0', 'off', 'false', 'no')


def screen_notice(screen):
    if (getattr(screen, '_state', '') not in ('live', 'reconnecting')
            or not getattr(screen, 'busy', False)):
        return None
    dashboard = getattr(screen, 'dashboard', None)
    wrapper = getattr(dashboard, '_notice', None)
    message = getattr(wrapper, 'message', None)
    if message is None or not getattr(message, 'message_id', None):
        return None
    # Only the bot's own status may be pinned, never user commands.
    sender = getattr(message, 'from_user', None)
    if sender is None or not getattr(sender, 'is_bot', False):
        return None
    return message


def music_text(music):
    track = getattr(music, 'current', None)
    if track is None:
        return None
    state = getattr(music, 'state', '')
    if state not in ('playing', 'paused'):
        return None
    title = escape(str(getattr(track, 'title', '') or 'Music')[:170])
    artist = escape(str(getattr(track, 'artist', '') or '')[:100])
    try:
        pos = max(0, int(music._elapsed()))
        duration = max(0, int(music._play_duration(track)))
    except (ValueError, TypeError, AttributeError):
        pos, duration = 0, 0
    return (f'<b>PLAY · {"PAUSED" if state == "paused" else "LIVE"}</b>\n'
            f'{title}\n{artist}\n'
            f'{pos // 60}:{pos % 60:02d} / {duration // 60}:{duration % 60:02d}\n'
            f'Queue: {len(getattr(music, "queue", ()))}\n'
            f'Use /stop to end the session.')


class SessionPins:
    def __init__(self, service):
        self.s = service
        self._id = None
        self._kind = None
        self._chat = None
        self._last_text = None
        self._edit_at = 0.0
        self._disabled_until = 0.0
        self._closed = False
        self._pending_unpins = set()
        self._last_pending_retry = 0.0
        self._state = Path(service.config.data_dir) / 'mg99_session_pin.json'
        self._lock = asyncio.Lock()

    def _load_stale(self):
        try:
            data = json.loads(self._state.read_text('utf-8'))
        except (OSError, ValueError, TypeError):
            return set()
        if not isinstance(data, dict):
            return set()
        found = set()
        try:
            pair = (int(data['chat_id']), int(data['message_id']))
            if pair[0] < 0 < pair[1]:
                found.add(pair)
        except (ValueError, KeyError, TypeError):
            pass
        for candidate in data.get('pending', [])[:30]:
            try:
                pair = (int(candidate[0]), int(candidate[1]))
                if pair[0] < 0 < pair[1]:
                    found.add(pair)
            except (ValueError, IndexError, TypeError):
                continue
        return found

    def _save(self):
        self._state.parent.mkdir(parents=True, exist_ok=True)
        if self._id is None and not self._pending_unpins:
            self._state.unlink(missing_ok=True)
            return
        payload = {'pending': [list(pair) for pair in sorted(self._pending_unpins)[:30]]}
        if self._id is not None:
            payload.update(chat_id=self._chat, message_id=self._id, kind=self._kind)
        target = self._state.with_name('.mg99_session_pin.tmp')
        with target.open('w', encoding='utf8') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(json.dumps(payload))
            f.flush()
            os.fsync(f.fileno())
        os.replace(target, self._state)

    async def _unpin(self, chat, mid):
        try:
            await asyncio.wait_for(self.s.bot.unpin_chat_message(chat_id=chat, message_id=mid), 12)
            LOG.info('MG99 PIN | unpinned chat=%s message_id=%s', chat, mid)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A missing message or an already removed pin is effectively clean.
            detail = str(exc).lower()
            if ('message to unpin not found' in detail or 'message is not pinned' in detail
                    or 'message to delete not found' in detail):
                return True
            LOG.warning('MG99 PIN | unpin_unavailable chat=%s message_id=%s reason=%s',
                        chat, mid, type(exc).__name__)
            return False

    async def _forget(self):
        chat, mid = self._chat, self._id
        self._chat = self._id = self._kind = self._last_text = None
        if mid is not None:
            self._pending_unpins.add((chat, mid))
        self._save()
        if mid is not None and await self._unpin(chat, mid):
            self._pending_unpins.discard((chat, mid))
            self._save()

    async def _retry_pending(self):
        if not self._pending_unpins or time.monotonic() - self._last_pending_retry < 30:
            return
        self._last_pending_retry = time.monotonic()
        for chat, mid in list(self._pending_unpins)[:3]:
            if await self._unpin(chat, mid):
                self._pending_unpins.discard((chat, mid))
        self._save()

    async def _pin(self, chat, mid, kind):
        if time.monotonic() < self._disabled_until:
            return False
        try:
            await asyncio.wait_for(self.s.bot.pin_chat_message(
                chat_id=chat, message_id=mid, disable_notification=True), 12)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('MG99 PIN | pin_unavailable chat=%s reason=%s', chat, type(exc).__name__)
            self._disabled_until = time.monotonic() + 120
            return False
        self._chat, self._id, self._kind = chat, mid, kind
        self._save()
        LOG.info('MG99 PIN | pinned chat=%s message_id=%s mode=%s', chat, mid, kind)
        return True

    # MG112_TELEGRAPH_PIN: only the existing Telegraph message is pinned.
    async def note_music_telegraph(self, track, message):
        if not enabled() or message is None:
            return
        music = getattr(self.s, 'music', None)
        if music is None or getattr(music, 'current', None) is not track:
            return
        if getattr(music, 'state', '') not in ('playing', 'paused'):
            return
        chat = getattr(message, 'chat_id', None)
        mid = getattr(message, 'message_id', None)
        if not isinstance(chat, int) or chat >= 0 or not isinstance(mid, int) or mid <= 0:
            return
        async with self._lock:
            if getattr(music, 'current', None) is not track or getattr(music, 'state', '') not in ('playing', 'paused'):
                return
            screen = getattr(self.s, 'screen', None)
            if screen and screen_notice(screen) is not None:
                return
            if (self._chat, self._id, self._kind) == (chat, mid, 'telegraph'):
                return
            if self._id is not None:
                await self._forget()
            self._mg112_candidate = (track, chat, mid)
            if await self._pin(chat, mid, 'telegraph'):
                self._mg112_track = track
                self._mg112_candidate = None
                LOG.info('MG112 PIN | telegraph_pinned chat=%s message=%s', chat, mid)

    async def check_once(self):
        async with self._lock:
            screen = getattr(self.s, 'screen', None)
            music = getattr(self.s, 'music', None)
            message = screen_notice(screen) if screen is not None else None
            if message is not None:
                chat, mid = int(message.chat_id), int(message.message_id)
                if (self._chat, self._id, self._kind) != (chat, mid, 'screen'):
                    await self._forget()
                    await self._pin(chat, mid, 'screen')
                return
            if self._kind == 'screen':
                await self._forget()
            current = getattr(music, 'current', None)
            playing = getattr(music, 'state', '') in ('playing', 'paused')
            if self._kind in ('play', 'telegraph'):
                if current is None or not playing or current is not getattr(self, '_mg112_track', None):
                    await self._forget()
                else:
                    return
            candidate = getattr(self, '_mg112_candidate', None)
            if candidate is not None:
                track, chat, mid = candidate
                if not playing or current is not track:
                    self._mg112_candidate = None
                elif self._id is None and time.monotonic() >= self._disabled_until:
                    if await self._pin(chat, mid, 'telegraph'):
                        self._mg112_track = track
                        self._mg112_candidate = None
            # No independent PLAY · LIVE message, no edits, no Telegram polling.

    async def run(self):
        if not enabled():
            LOG.info('MG99 PIN | disabled by MG99_SESSION_PIN=0')
            return
        LOG.info('MG99 PIN | monitor_started')
        # MG112_LEGACY_STATUS_CLEANUP: remove only a formerly bot-generated status.
        try:
            old_state = json.loads(self._state.read_text('utf8'))
            if isinstance(old_state, dict) and old_state.get('kind') == 'play':
                cid, mid = int(old_state['chat_id']), int(old_state['message_id'])
                if cid < 0 < mid:
                    try:
                        await asyncio.wait_for(self.s.bot.delete_message(chat_id=cid, message_id=mid), 8)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        LOG.info('MG112 PIN | legacy_status_cleanup_unavailable')
        except (OSError, ValueError, KeyError, TypeError):
            pass
        stale = self._load_stale()
        if stale:
            # A fresh process cannot still own its previous process's live stream.
            self._pending_unpins.update(stale)
            await self._retry_pending()
        try:
            while not self._closed:
                try:
                    await self.check_once()
                    await self._retry_pending()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.warning('MG99 PIN | status_update_error reason=%s', type(exc).__name__)
                await asyncio.sleep(2)
        finally:
            if self._id is not None:
                try:
                    await self._forget()
                except Exception:
                    LOG.warning('MG99 PIN | shutdown_cleanup_deferred')

    async def close(self):
        self._closed = True
        async with self._lock:
            await self._forget()
