"""BEHANC 6.28.36: single live group, fail-closed Telegram update ingress.

No dependency on stale groups, bot names, administrator accounts, or UI command sets.
Incoming group updates from ALL other groups are ignored before ALL extensions.
"""
from __future__ import annotations
import logging
import os
from telegram import Update
from telegram.ext import ApplicationHandlerStop, TypeHandler

LOG = logging.getLogger('BEHANC_GROUP_ISOLATION_62836')


def current_group():
    raw = os.environ.get('MEDIAGUARD_ALLOWED_GROUP_IDS', '').strip()
    voice = os.environ.get('VOICE_CHAT_ID', '').strip()
    if not raw or not voice or not raw.lstrip('-').isdigit() or not voice.lstrip('-').isdigit():
        raise RuntimeError('ISOLATION SAFE STOP: grupo principal ausente no ambiente')
    if ',' in raw or ' ' in raw or int(raw) >= 0 or int(voice) != int(raw):
        raise RuntimeError('ISOLATION SAFE STOP: configure EXATAMENTE UM grupo, igual ao VOICE_CHAT_ID')
    return int(raw)


def allowed_chat(chat_id):
    if chat_id is None:
        return True
    # Private chat remains available for legitimate commands; dedicated group
    # selectors are constrained separately at the Database layer.
    return int(chat_id) >= 0 or int(chat_id) == current_group()


async def reject_other_groups(update: Update, context):
    group = current_group()
    chat = update.effective_chat
    if chat is not None and chat.id < 0 and chat.id != group:
        LOG.warning('ISOLATION | rejected foreign chat update | chat_id=%s', chat.id)
        raise ApplicationHandlerStop
    # Poll answers and other update types without a chat identity must not be
    # routed into group-specific modules. These are not in the configured
    # allowed_updates in the inspected 2026-10-21 entry point.
    if chat is None and getattr(update, 'poll_answer', None) is not None:
        raise ApplicationHandlerStop


def install(app, service=None):
    group = current_group()
    # Earlier than all normal group 0-2 handlers, including third-party modules.
    app.add_handler(TypeHandler(Update, reject_other_groups, block=True), group=-10000)
    LOG.info('ISOLATION | inbound updates restricted to single group %s', group)
    return group
