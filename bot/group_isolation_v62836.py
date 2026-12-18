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
        raise RuntimeError('ISOLATION: set MEDIAGUARD_ALLOWED_GROUP_IDS and VOICE_CHAT_ID')
    if ',' in raw or ' ' in raw or int(raw) >= 0 or int(voice) != int(raw):
        raise RuntimeError('ISOLATION: configure exactly one group, equal to VOICE_CHAT_ID')
    return int(raw)


_ACTIVE = None   # set once by install(); the handler never re-reads the environment


def allowed_ids():
    """The one source of truth for which group chats the bot serves (frozenset of chat ids)."""
    return frozenset({_ACTIVE if _ACTIVE is not None else current_group()})


def is_allowed(chat_id):
    try:
        return int(chat_id) in allowed_ids()
    except (TypeError, ValueError, RuntimeError):
        return False


def allowed_chat(chat_id):
    if chat_id is None:
        return True
    # Private chat remains available for legitimate commands; dedicated group
    # selectors are constrained separately at the Database layer.
    return int(chat_id) >= 0 or is_allowed(chat_id)


async def reject_other_groups(update: Update, context):
    # Fail closed: with no validated group every group update is dropped. Never raise
    # here; an exception inside a handler lets PTB continue to the other groups.
    chat = update.effective_chat
    if chat is not None and chat.id < 0 and chat.id != _ACTIVE:
        LOG.warning('ISOLATION | rejected foreign chat update | chat_id=%s', chat.id)
        raise ApplicationHandlerStop
    # Poll answers and other update types without a chat identity must not be
    # routed into group-specific modules. These are not in the configured
    # allowed_updates in the inspected 2026-10-21 entry point.
    if chat is None and getattr(update, 'poll_answer', None) is not None:
        raise ApplicationHandlerStop


def install(app, service=None):
    global _ACTIVE
    group = current_group()   # invalid or missing configuration stops the boot here
    _ACTIVE = group
    # Earlier than all normal group 0-2 handlers, including third-party modules.
    app.add_handler(TypeHandler(Update, reject_other_groups, block=True), group=-10000)
    LOG.info('ISOLATION | inbound updates restricted to single group %s', group)
    return group
