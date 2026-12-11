"""BEHANC media retention: command self-recovery, persistent queue, isolated worker.

Compatible with the original v6.29.50 module and fresh v6.29.51 integration.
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
KINDS = ('photo', 'video', 'sticker', 'animation', 'video_note', 'audio', 'voice')


def duration(text):
    m = DURATION.fullmatch(str(text).strip())
    if m is None:
        return None
    seconds = int(m.group(1)) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[m.group(2).lower()]
    return seconds if 1 <= seconds <= MAX_SEC else None


def media_type(msg):
    return next((kind for kind in KINDS if getattr(msg, kind, None)), None)


def retry_wait(exc, attempts):
    if isinstance(exc, RetryAfter):
        value = getattr(exc, 'retry_after', 0)
        seconds = value.total_seconds() if isinstance(value, timedelta) else float(value or 0)
        return max(2, min(1800, seconds + 1))
    if isinstance(exc, (NetworkError, TimedOut)):
        return min(300, 2 ** min(8, attempts) + 1)
    if isinstance(exc, (Forbidden, BadRequest)):
        return 600
    return min(600, 2 ** min(8, attempts) + 1)


def gone(exc):
    return isinstance(exc, BadRequest) and any(s in str(exc).lower() for s in (
        'message to delete not found', 'message not found'))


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
        # Avoid contending with moderation/deleteMessage and 1GB VPS resources.
        self._semaphore = asyncio.Semaphore(2)
        self.handlers = []

    def allowed(self, chat):
        return (chat is not None and chat.type in ('group', 'supergroup')
                and self.runtime.allowed(chat.id))

    async def _reply(self, msg, text, chat_id):
        try:
            await msg.reply_text(text, read_timeout=8, write_timeout=8,
                                 connect_timeout=8, pool_timeout=5)
        except asyncio.CancelledError:
            raise
        except TelegramError:
            LOG.exception('DELC_REPLY_FAILED chat=%s (Telegram transport)', chat_id)
            raise
        LOG.info('DELC_REPLY_OK chat=%s', chat_id)

    async def command(self, update, context):
        chat, user, msg = update.effective_chat, update.effective_user, update.message
        if not msg or not chat or chat.type not in ('group', 'supergroup'):
            return
        if not user or user.id != self.owner:
            LOG.warning('DELC_DENIED chat=%s reason=owner_only actor=%s', chat.id,
                        getattr(user, 'id', None))
            raise ApplicationHandlerStop
        if not self.allowed(chat):
            LOG.warning('DELC_DENIED chat=%s reason=group_not_authorized', chat.id)
            raise ApplicationHandlerStop

        LOG.info('DELC_COMMAND chat=%s started=%s', chat.id, self._started)
        try:
            # Recover if upgraded runtime startup hooks were bypassed or failed.
            await asyncio.wait_for(self.start(), timeout=8)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('DELC_INIT_FAILED chat=%s', chat.id)
            await self._reply(msg, 'Falha ao iniciar /delc. Verifique DELC_INIT_FAILED nos logs.', chat.id)
            raise ApplicationHandlerStop

        args = getattr(context, 'args', None) or []
        action = str(args[0]).lower().strip() if args else 'status'
        try:
            if action in ('off', 'disable', '0'):
                cfg = await self.store.call('config', chat.id)
                await self.store.call('set', chat.id, False, (cfg or {}).get('delay_seconds', 300))
                reply = 'Exclusão automática desativada. Mídias já agendadas permanecem na fila.'
            elif action == 'status':
                cfg = await self.store.call('config', chat.id)
                stats = await self.store.call('stats', chat.id)
                delay = cfg['delay_seconds'] if cfg else 0
                status = 'ativada' if cfg and cfg['enabled'] else 'desativada'
                reply = (f'Exclusão de mídias: {status} | intervalo: {delay}s | '
                         f'pendentes: {stats["pending"]} | falhas: {stats["failed"]}')
            elif (seconds := duration(action)) is not None:
                await self.store.call('set', chat.id, True, seconds)
                reply = f'Exclusão automática ativada: {action}.'
                LOG.info('DELC_CONFIGURED chat=%s delay_seconds=%s', chat.id, seconds)
            else:
                reply = 'Uso: /delc 30s | 5m | 7m | 1h | off | status (máximo 47h).'
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('DELC_DB_FAILED chat=%s', chat.id)
            await self._reply(msg, 'Falha ao salvar /delc. Verifique DELC_DB_FAILED nos logs.', chat.id)
            raise ApplicationHandlerStop
        await self._reply(msg, reply, chat.id)
        raise ApplicationHandlerStop

    async def observe(self, update, context):
        msg = update.message
        chat = update.effective_chat
        if not msg or not self.allowed(chat):
            return
        pin = getattr(msg, 'pinned_message', None)
        if pin is not None:
            await self.start()
            await self.store.call('pin', chat.id, pin.message_id)
        if getattr(msg, 'is_pinned', False) or getattr(msg, 'sender_chat', None):
            return
        user = getattr(msg, 'from_user', None)
        if user is None or getattr(user, 'is_bot', False):
            return
        kind = media_type(msg)
        if not kind:
            return
        try:
            # Do not lose new media if the original start hook never ran.
            await self.start()
            config = await self.store.call('config', chat.id)
            if not config or not config['enabled']:
                return
            stamp = msg.date.timestamp() if getattr(msg, 'date', None) else time.time()
            now = time.time()
            if stamp < now - 47 * 3600 or stamp > now + 180:
                LOG.warning('DELC_STALE_MEDIA chat=%s mid=%s', chat.id, msg.message_id)
                return
            due = stamp + config['delay_seconds']
            await self.store.call('enqueue', chat.id, msg.message_id, kind, due, stamp)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('DELC_ENQUEUE_FAILED chat=%s mid=%s', chat.id, msg.message_id)
            # No fatal exception: moderation and XP handlers still receive update.

    async def one(self, job):
        chat, mid = int(job['chat']), int(job['mid'])
        async with self._semaphore:
            if not self.runtime.allowed(chat):
                await self.store.call('retry', chat, mid, int(job['attempts']) + 1,
                                      time.time() + 3600, 'group_not_authorized')
                return
            if time.time() - float(job['created_at']) >= 47.5 * 3600:
                await self.store.call('fail', chat, mid, 'telegram_age_limit')
                LOG.warning('DELC_MEDIA_EXPIRED chat=%s mid=%s', chat, mid)
                return
            try:
                await self.bot.delete_message(chat_id=chat, message_id=mid,
                                              read_timeout=10, write_timeout=10,
                                              connect_timeout=10, pool_timeout=5)
            except asyncio.CancelledError:
                raise
            except TelegramError as exc:
                if gone(exc):
                    await self.store.call('complete', chat, mid)
                    return
                tries = int(job['attempts']) + 1
                await self.store.call('retry', chat, mid, tries,
                                      time.time() + retry_wait(exc, tries), type(exc).__name__)
                LOG.warning('DELC_RETRY chat=%s mid=%s error=%s attempt=%s',
                            chat, mid, type(exc).__name__, tries)
            else:
                await self.store.call('complete', chat, mid)

    async def loop(self):
        try:
            while not self._closed:
                try:
                    rows = await self.store.call('due', time.time(), 12)
                    if rows:
                        await asyncio.gather(*(self.one(job) for job in rows))
                    else:
                        await asyncio.sleep(0.9)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOG.exception('DELC_WORKER_ERROR')
                    await asyncio.sleep(3)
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
