"""BEHANC media retention: command self-recovery, persistent queue, isolated worker.

Compatible with the original v6.29.50 module and fresh v6.29.51 integration.

Jobs leave the queue only when Telegram answered for them. A bad network or a 429 pauses
the worker and leaves every row alone; a missing admin right parks the chat's rows and is
named in /delc status; a refusal of one message is final for that message only.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
import functools
import logging
import re
import time

from telegram import Update
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import ApplicationHandlerStop, CommandHandler, TypeHandler
from .store import Store

LOG = logging.getLogger('behanc.media_retention51')
DURATION = re.compile(r'^([1-9][0-9]{0,6})([smhd])$', re.IGNORECASE)
MAX_SEC = 47 * 3600
KINDS = ('photo', 'video', 'sticker', 'animation', 'video_note', 'audio', 'voice', 'story', 'paid_media')
DOC_MIME = ('image/', 'video/', 'audio/')
DOC_EXT = ('.mp4', '.mov', '.mkv', '.webm', '.avi', '.m4v', '.3gp', '.gif', '.jpg', '.jpeg', '.png', '.webp',
           '.heic', '.bmp', '.mp3', '.m4a', '.ogg', '.opus', '.wav', '.flac')
BATCH = 100                  # deleteMessages accepts 1-100 ids per call
AGE_LIMIT = 48 * 3600        # Bot API: older messages may be refused; still tried once
BACKLOG_GRACE = 20           # late updates: let a pin that follows in the backlog win
TIMEOUTS = dict(read_timeout=30, write_timeout=30, connect_timeout=20, pool_timeout=10)
NO_RIGHT = 'no_delete_right'
REASONS = {
    NO_RIGHT: "i'm missing the \"delete messages\" admin right",
    'too_old': 'older than 48h, telegram refused',
    'telegram_age_limit': 'older than 48h, telegram refused',
    'refused': 'telegram refused that message',
    'group_not_authorized': "this group isn't on my list",
}


def duration(text):
    m = DURATION.fullmatch(str(text).strip())
    if m is None:
        return None
    seconds = int(m.group(1)) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[m.group(2).lower()]
    return seconds if 1 <= seconds <= MAX_SEC else None


def media_type(msg):
    kind = next((kind for kind in KINDS if getattr(msg, kind, None)), None)
    if kind:
        return kind
    doc = getattr(msg, 'document', None)   # photos, clips and songs sent "as a file"
    if doc is not None and (str(getattr(doc, 'mime_type', '') or '').lower().startswith(DOC_MIME)
                            or str(getattr(doc, 'file_name', '') or '').lower().endswith(DOC_EXT)):
        return 'document'
    return None


def flood_wait(exc):
    value = getattr(exc, 'retry_after', 0)
    seconds = value.total_seconds() if isinstance(value, timedelta) else float(value or 0)
    return max(2, min(3600, seconds + 1))


def gone(exc):
    return isinstance(exc, BadRequest) and any(s in str(exc).lower() for s in (
        'message to delete not found', 'message not found', 'message_id_invalid'))


def rights_error(exc):
    text = str(exc).lower()
    return isinstance(exc, Forbidden) or 'not enough rights' in text or 'admin_required' in text


def span(seconds):
    seconds = int(seconds)
    for size, unit in ((3600, 'h'), (60, 'm')):
        if seconds >= size and seconds % size == 0:
            return f'{seconds // size}{unit}'
    if seconds < 60:
        return f'{seconds}s'
    if seconds < 3600:
        return f'{seconds // 60}m {seconds % 60}s'
    return f'{seconds // 3600}h {seconds % 3600 // 60}m'


class Retention:
    def __init__(self, upgrade):
        self.upgrade = upgrade
        self.runtime = upgrade.r
        self.app = self.runtime.app
        self.bot = self.runtime.bot
        self.owner = int(self.runtime.owner)
        self.store = Store(self.runtime.s.config.data_dir)
        self.task = None
        self._closed = False
        self._started = False
        self._start_lock = asyncio.Lock()
        self._pause_until = 0.0      # monotonic; 429 or a dead network stops every request
        self._net_fails = 0
        self._blocked = set()        # chats already reported as missing the delete right
        self._broken = False
        self.handlers = []
        self.runtime.s.media_retention51 = self   # own_media_retention queues the bot's media here

    def allowed(self, chat):
        return (chat is not None and chat.type in ('group', 'supergroup')
                and self.runtime.allowed(chat.id))

    async def _reply(self, msg, text, chat_id):
        try:
            await msg.reply_text(text, **TIMEOUTS)
        except TelegramError as exc:
            # The setting is already saved; a lost reply is not a failed command.
            LOG.warning('DELC_REPLY_FAILED chat=%s reason=%s', chat_id, type(exc).__name__)
            return
        LOG.info('DELC_REPLY_OK chat=%s', chat_id)

    async def command(self, update, context):
        chat, user, msg = update.effective_chat, update.effective_user, update.message
        if not msg or not chat or chat.type not in ('group', 'supergroup'):
            return
        if not user or user.id != self.owner:
            LOG.info('DELC_DENIED chat=%s reason=owner_only actor=%s', chat.id,
                        getattr(user, 'id', None))
            raise ApplicationHandlerStop
        if not self.allowed(chat):
            LOG.info('DELC_DENIED chat=%s reason=group_not_authorized', chat.id)
            raise ApplicationHandlerStop

        LOG.info('DELC_COMMAND chat=%s started=%s', chat.id, self._started)
        try:
            # Recover if upgraded runtime startup hooks were bypassed or failed.
            await asyncio.wait_for(self.start(), timeout=30)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('DELC_INIT_FAILED chat=%s', chat.id)
            await self._reply(msg, "/delc couldn't start\n\nupd: it's in the logs as DELC_INIT_FAILED", chat.id)
            raise ApplicationHandlerStop

        args = getattr(context, 'args', None) or []
        action = str(args[0]).lower().strip() if args else 'status'
        try:
            if action in ('off', 'disable', '0'):
                cfg = await self.store.call('config', chat.id)
                await self.store.call('set', chat.id, False, (cfg or {}).get('delay_seconds', 300))
                reply = 'auto delete is off\n\nmedia already in line still goes'
            elif action == 'status':
                reply = await self.status_text(chat.id)
            elif (seconds := duration(action)) is not None:
                await self.store.call('set', chat.id, True, seconds)
                await self.store.call('release', chat.id)
                reply = f'auto delete is on, media goes after {span(seconds)}'
                if await self.can_delete(chat.id) is False:
                    reply += '\n\nbut ' + REASONS[NO_RIGHT] + ', so nothing goes until i get it'
                LOG.info('DELC_CONFIGURED chat=%s delay_seconds=%s', chat.id, seconds)
            else:
                reply = 'try /delc 30s, 5m, 1h, off or status\n\nmax is 47h'
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('DELC_DB_FAILED chat=%s', chat.id)
            await self._reply(msg, "/delc couldn't save that\n\nupd: it's in the logs as DELC_DB_FAILED", chat.id)
            raise ApplicationHandlerStop
        await self._reply(msg, reply, chat.id)
        raise ApplicationHandlerStop

    async def can_delete(self, chat_id):
        """True/False from Telegram, None when it could not be asked."""
        try:
            me = await self.bot.get_chat_member(chat_id, self.bot.id)
        except TelegramError:
            return None
        return me.status == 'creator' or bool(getattr(me, 'can_delete_messages', False))

    async def status_text(self, chat_id):
        cfg = await self.store.call('config', chat_id)
        stats = await self.store.call('stats', chat_id)
        right = await self.can_delete(chat_id)
        if right:
            await self.store.call('release', chat_id)
        lines = [f'auto delete is on, media goes after {span(cfg["delay_seconds"])}'
                 if cfg and cfg['enabled'] else 'auto delete is off']
        line = f'{stats["pending"]} waiting'
        if stats['late']:
            line += f', {stats["late"]} of them late'
        lines.append(line)
        if right is False:
            lines.append(REASONS[NO_RIGHT] + ', so nothing goes until i get it')
        elif stats['late'] and self._net_fails:
            lines.append("telegram isn't answering rn, i keep trying")
        if stats['failed']:
            why = ', '.join(f'{n} {REASONS.get(reason, reason)}' for reason, n in stats['failed'].items())
            lines.append("couldn't delete: " + why)
        return '\n\n'.join(lines)

    async def enqueue(self, chat_id, message_id, kind, stamp):
        """Queue one message when /delc is on for this chat. Returns True when queued."""
        config = await self.store.call('config', chat_id)
        if not config or not config['enabled']:
            return False
        now = time.time()
        stamp = min(stamp, now)
        due = stamp + config['delay_seconds']
        if due < now:
            due = now + BACKLOG_GRACE
        await self.store.call('enqueue', chat_id, message_id, kind, due, stamp)
        return True

    async def observe(self, update, context):
        chat = update.effective_chat
        if not self.allowed(chat):
            return
        msg = update.message
        try:
            if getattr(update, 'my_chat_member', None):
                await self.start()
                await self.store.call('release', chat.id)   # rights may have changed: try again now
                return
            if not msg:
                return
            pin = getattr(msg, 'pinned_message', None)
            if pin is not None:
                await self.start()
                await self.store.call('pin', chat.id, pin.message_id)
                return
            # Linked-channel posts stay. Anonymous admins and members posting as a channel do not.
            if getattr(msg, 'is_automatic_forward', False):
                return
            kind = media_type(msg)
            if not kind:
                return
            await self.start()
            user = getattr(msg, 'from_user', None)
            if user is not None and await self._exempt(chat.id, user.id):
                return
            stamp = msg.date.timestamp() if getattr(msg, 'date', None) else time.time()
            await self.enqueue(chat.id, msg.message_id, kind, stamp)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('DELC_ENQUEUE_FAILED chat=%s mid=%s', chat.id, getattr(msg, 'message_id', None))
            # No fatal exception: moderation and XP handlers still receive update.

    async def _exempt(self, chat_id, user_id):
        """/antidelete list; a problem there must not stop the queue."""
        try:
            return await self.runtime.s.db.is_exempt(chat_id, user_id)
        except Exception as exc:
            LOG.debug('DELC exemption lookup failed: %s', type(exc).__name__)
            return False

    async def _held_until(self, job):
        """An open quiz still needs its photo (quiz_poll_media_guard)."""
        guard = getattr(self.runtime.s, 'quiz_photo_guard_v62759', None)
        if guard is None or job['media_type'] != 'photo':
            return 0
        row = await asyncio.to_thread(guard._deadline, job['chat'], job['mid'])
        return float(row[1]) if row else 0

    def _pause(self, exc):
        """429 or transport failure: stop asking for a while; the queue is untouched."""
        if isinstance(exc, RetryAfter):
            wait = flood_wait(exc)
            LOG.info('DELC_FLOOD_WAIT seconds=%.0f', wait)
        else:
            self._net_fails += 1
            wait = min(60, 2 ** min(6, self._net_fails))
            if self._net_fails == 5:
                LOG.warning('DELC_NETWORK telegram unreachable, still retrying reason=%s', type(exc).__name__)
        self._pause_until = time.monotonic() + wait

    async def _park(self, chat, error):
        await self.store.call('park', chat, time.time() + 600, NO_RIGHT)
        if chat not in self._blocked:
            self._blocked.add(chat)
            LOG.warning('DELC_NO_RIGHT chat=%s the bot needs the "delete messages" admin right (%s)', chat, error)

    async def batch(self, chat, jobs):
        """Delete one chat's due messages; stops at the first answer that concerns all of them."""
        now = time.time()
        if not self.runtime.allowed(chat):
            await self.store.call('park', chat, now + 3600, 'group_not_authorized')
            return
        ready = []
        for job in jobs:
            until = await self._held_until(job)
            if until > now:
                await self.store.call('retry', chat, job['mid'], job['attempts'], until, 'quiz_open')
            else:
                ready.append(job)
        fresh = [job for job in ready if now - job['created_at'] < AGE_LIMIT]
        if len(fresh) > 1:
            mids = [job['mid'] for job in fresh]
            try:
                await self.bot.delete_messages(chat_id=chat, message_ids=mids, **TIMEOUTS)
            except (BadRequest, Forbidden):
                pass          # one message spoils the call: ask one by one for the exact reason
            except (RetryAfter, NetworkError) as exc:
                self._pause(exc)
                return
            else:
                await self._done(chat, mids)
                ready = [job for job in ready if job not in fresh]
        for job in ready:
            if not await self.one(job):
                return

    async def _done(self, chat, mids):
        self._net_fails = 0
        self._blocked.discard(chat)
        await self.store.call('complete', chat, mids)

    async def one(self, job):
        """False when the rest of the chat must wait too."""
        chat, mid = int(job['chat']), int(job['mid'])
        try:
            await self.bot.delete_message(chat_id=chat, message_id=mid, **TIMEOUTS)
        except (BadRequest, Forbidden) as exc:      # BadRequest is a NetworkError in PTB: keep it first
            self._net_fails = 0
            if gone(exc):
                await self.store.call('complete', chat, [mid])
                return True
            # "can't be deleted" covers both a missing right and an old message: ask which one.
            if rights_error(exc) or await self.can_delete(chat) is False:
                await self._park(chat, exc)
                return False
            old = time.time() - float(job['created_at']) >= AGE_LIMIT
            await self.store.call('fail', chat, mid, 'too_old' if old else 'refused')
            LOG.info('DELC_REFUSED chat=%s mid=%s reason=%s', chat, mid, exc)
            return True
        except (RetryAfter, NetworkError) as exc:
            self._pause(exc)
            return False
        except TelegramError as exc:
            tries = int(job['attempts']) + 1
            if tries >= 12:
                await self.store.call('fail', chat, mid, type(exc).__name__)
            else:
                await self.store.call('retry', chat, mid, tries, time.time() + min(600, 2 ** tries), type(exc).__name__)
            return True
        await self._done(chat, [mid])
        return True

    async def tick(self):
        """One pass over the due rows. Returns how long to sleep before the next one."""
        wait = self._pause_until - time.monotonic()
        if wait > 0:
            return min(wait, 60)
        rows = await self.store.call('due', time.time(), BATCH)
        if not rows:
            return 5
        chats = {}
        for job in rows:
            chats.setdefault(int(job['chat']), []).append(job)
        for chat, jobs in chats.items():
            await self.batch(chat, jobs)
            if self._pause_until > time.monotonic():
                break
        return 0.2

    async def loop(self):
        try:
            while not self._closed:
                try:
                    delay = await self.tick()
                    self._broken = False
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Same fault every few seconds: one full trace, then silence until it clears.
                    if not self._broken:
                        LOG.exception('DELC_WORKER_ERROR')
                    self._broken = True
                    delay = 10
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            pass

    async def start(self):
        if self._started and self.task and not self.task.done():
            return
        async with self._start_lock:
            if self._started and self.task and not self.task.done():
                return
            if self._closed:
                raise RuntimeError('Retention is shutting down')
            await self.store.call('init')
            self.task = asyncio.create_task(self.loop(), name='behanc_media_retention_62951')
            self._started = True
            LOG.info('DELC_WORKER_READY persistent_queue=1 module=v6.29.51')

    async def close(self):
        async with self._start_lock:
            self._closed = True
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
                self.task = None
            self._started = False


def install(upgrade):
    # Preserve existing application and repository boundaries.
    for attr in ('media_retention50', 'media_retention51'):
        current = getattr(upgrade, attr, None)
        if current is not None:
            return current
    manager = Retention(upgrade)
    upgrade.media_retention51 = manager
    for handler, group in (
        (TypeHandler(Update, manager.observe), -2_000_010),
        (CommandHandler('delc', manager.command), -2_000_009),
    ):
        manager.app.add_handler(handler, group=group)
        manager.runtime.wrap_handler(handler)
        manager.handlers.append((handler, group))
    previous_start, previous_close = upgrade.start, upgrade.close

    @functools.wraps(previous_start)
    async def start_with_retention(*args, **kwargs):
        try:
            return await previous_start(*args, **kwargs)
        finally:
            # Other modules may fail or skip lifecycle hooks; /delc also
            # performs lazy initialization on command and media receipt.
            try:
                await manager.start()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.exception('DELC_BOOT_FAILED')

    @functools.wraps(previous_close)
    async def close_with_retention(*args, **kwargs):
        await manager.close()
        return await previous_close(*args, **kwargs)

    upgrade.start = start_with_retention
    upgrade.close = close_with_retention
    LOG.info('DELC_HANDLER_REGISTERED group=-2000009')
    return manager
