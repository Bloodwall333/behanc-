"""Consent-based queue cleanup after verified MTProto group-call departure.

Never infer absence from group membership, Telegram getChatMember, network errors,
or missing a partial participant page. Each user must explicitly consent.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import defaultdict
from dataclasses import dataclass

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler
from telegram.error import TelegramError

LOG = logging.getLogger('media_guard.music.presence')


@dataclass
class Prompt:
    token: str
    user_id: int
    chat_id: int
    message_chat_id: int
    message_id: int
    sent_at: float


class MusicPresence:
    """Polls through existing voice child RPC, never opens another MTProto login."""
    def __init__(self, service):
        self.service = service
        self.pending: dict[int, Prompt] = {}
        self.absence: dict[int, int] = defaultdict(int)
        self.decision: set[int] = set()
        self.allowed_offline: set[int] = set()
        self.present: set[int] = set()
        self.seen_in_call: set[int] = set()
        self.last_complete_at = 0.0
        self.interval = 9
        self._last_unknown = 0.0

    @staticmethod
    def keyboard(token):
        def button(label, style, code):
            try:
                return InlineKeyboardButton(label, callback_data=f'mg20:{token}:{code}', style=style)
            except TypeError:
                return InlineKeyboardButton(label, callback_data=f'mg20:{token}:{code}')
        return InlineKeyboardMarkup([[button('Yes', 'success', 'y'), button('No', 'danger', 'n')]])

    def requesters(self):
        music = self.service.music
        ids = {int(x.requester) for x in music.queue if int(x.requester) > 0}
        if music.current and int(music.current.requester) > 0:
            ids.add(int(music.current.requester))
        return ids

    async def _safe_delete(self, prompt):
        try:
            await self.service.bot.delete_message(prompt.message_chat_id, prompt.message_id)
        except TelegramError:
            # If deletion is prohibited, remove interactive controls instead.
            try:
                await self.service.bot.edit_message_reply_markup(prompt.message_chat_id, prompt.message_id, reply_markup=None)
            except TelegramError:
                LOG.info('MG20 prompt delete unavailable')

    async def _prompt(self, uid):
        if uid in self.pending or uid in self.decision:
            return
        token = secrets.token_hex(6)
        markup = self.keyboard(token)
        text = 'Do you want to end your music session?'
        sent = None
        try:
            sent = await self.service.bot.send_message(uid, text, reply_markup=markup)
        except TelegramError:
            try:
                sent = await self.service.bot.send_message(self.service.voice.cfg.chat_id, text,
                                                          reply_markup=markup)
            except TelegramError:
                LOG.warning('MG20 presence confirmation undeliverable; preserving queue')
                self.decision.add(uid)
                return
        self.pending[uid] = Prompt(token, uid, self.service.voice.cfg.chat_id,
                                   sent.chat_id, sent.message_id, time.monotonic())
        LOG.info('MG20 confirmation sent for departed requester')

    async def callback(self, update, context):
        q = update.callback_query
        if not q or not q.data or not update.effective_user:
            return
        try:
            _, token, decision = q.data.split(':')
        except ValueError:
            await q.answer();return
        uid = update.effective_user.id
        pending = self.pending.get(uid)
        if not pending or pending.token != token or decision not in ('y','n'):
            await q.answer('Not your session.', show_alert=False)
            return
        # Consume exactly once before any await; prevents duplicated actions.
        self.pending.pop(uid, None)
        self.decision.add(uid)
        try:
            await q.answer()
        except TelegramError:
            pass
        try:
            if decision == 'y':
                result = await self.cancel_requester(uid)
                LOG.info('MG20 music session canceled | queued=%d | playing=%s',result[0],result[1])
            else:
                self.allowed_offline.add(uid)
        finally:
            await self._safe_delete(pending)

    async def cancel_requester(self, uid):
        music = self.service.music
        async with music.lock:
            before = len(music.queue)
            music.queue = type(music.queue)(item for item in music.queue if item.requester != uid)
            skipped = bool(music.current and music.current.requester == uid)
            if skipped:
                music._request_skip = True
            removed = before - len(music.queue)
            # Keep previously queued tracks of others in their original order.
        return removed, skipped

    def next_index(self, queue):
        # Loss of Telegram MTProto certainty must preserve existing queue behavior.
        if not self.last_complete_at or time.monotonic()-self.last_complete_at > 32:
            return 0
        for index, track in enumerate(queue):
            if track.requester in self.present or track.requester in self.allowed_offline:
                return index
        # Wait for an eligible requester. Do not destroy their queued songs.
        return None

    async def _visit(self, members):
        tracked = self.requesters()
        gone = set(self.pending) - tracked
        for uid in gone:
            prompt = self.pending.pop(uid)
            await self._safe_delete(prompt)
        # Re-entering the call resets the leave decision only for this visit.
        for uid in tracked:
            if uid in members:
                self.absence[uid] = 0
                self.seen_in_call.add(uid)
                if uid not in self.present:
                    self.decision.discard(uid)
                    self.allowed_offline.discard(uid)
                    prompt = self.pending.pop(uid, None)
                    if prompt:
                        await self._safe_delete(prompt)
            else:
                self.absence[uid] += 1
                # Require two successful COMPLETE checks, not transient missing pages.
                if self.absence[uid] >= 2 and uid in self.seen_in_call and uid not in self.decision:
                    await self._prompt(uid)
        self.present = set(members)
        for uid in list(self.absence):
            if uid not in tracked:
                self.absence.pop(uid, None)
                self.decision.discard(uid)
                self.allowed_offline.discard(uid)
                self.seen_in_call.discard(uid)

    async def monitor(self):
        while True:
            try:
                voice = self.service.voice
                if voice.connected and voice.driver and getattr(voice.driver, 'alive', False) and self.requesters():
                    result = await voice.driver.participants(voice.cfg.chat_id)
                    if result.get('known') and result.get('complete'):
                        self.last_complete_at = time.monotonic()
                        await self._visit(set(int(x) for x in result.get('users', []) if int(x) > 0))
                    else:
                        # Network uncertainty NEVER proves departure.
                        self.absence.clear()
                else:
                    self.absence.clear()
                # Stale prompts may outlive shutdowns/disconnections; delete UI, preserve playback.
                for uid, p in tuple(self.pending.items()):
                    if time.monotonic()-p.sent_at > 120:
                        self.pending.pop(uid,None);self.decision.add(uid)
                        await self._safe_delete(p)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.absence.clear()
                LOG.warning('MG20 presence poll skipped: %s', type(exc).__name__)
            await asyncio.sleep(self.interval)


def install(app, service):
    session = MusicPresence(service)
    service.music_presence = session
    # Dedicated callback namespace. Other bots' callback handlers are not modified.
    app.add_handler(CallbackQueryHandler(session.callback, pattern=r'^mg20:[0-9a-f]{12}:[yn]$'), group=-25)
    return session
