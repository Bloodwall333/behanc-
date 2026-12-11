"""BEHANC 6.28.60: authorized Telegram native admin operations.

Installs before legacy ModerationExtension.install registers bound handlers.
Does NOT monkeypatch bot transport or modify other command routes.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from types import MethodType

LOG = logging.getLogger('media_guard.adm60')


def _timeout(env, default, minimum, maximum):
    try:
        n = float(os.environ.get(env, default))
        return max(minimum, min(maximum, n)) if n == n else default
    except (ValueError, TypeError):
        return default


def _options():
    # Only administration calls; polling and deletion transport are unaffected.
    return dict(connect_timeout=_timeout('ADM60_CONNECT_TIMEOUT', 7.0, 3, 20),
                read_timeout=_timeout('ADM60_READ_TIMEOUT', 14.0, 7, 60),
                pool_timeout=_timeout('ADM60_POOL_TIMEOUT', 6.0, 3, 20))


async def _operator(ext, update, promote):
    from .moderation_ext_v625 import ChatMemberStatus
    chat = ext._group(update)
    user = update.effective_user
    if not user:
        raise PermissionError('An identifiable administrator is required.')
    started = time.monotonic()
    actor, bot_member = await asyncio.gather(
        ext.s.bot.get_chat_member(chat.id, user.id, **_options()),
        ext.s.bot.get_chat_member(chat.id, ext.s.bot.id, **_options()))
    from .handlers import OWNER_ID
    if not (actor.status == ChatMemberStatus.OWNER or
            (actor.status == ChatMemberStatus.ADMINISTRATOR and user.id == OWNER_ID)):
        raise PermissionError('Only the group owner or configured bot owner (as administrator) may manage administrators.')
    if bot_member.status not in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
        raise PermissionError('The bot must be a group administrator.')
    if not getattr(bot_member, 'can_promote_members', False) and bot_member.status != ChatMemberStatus.OWNER:
        raise PermissionError('The bot needs Add new administrators permission.')
    if promote and not getattr(bot_member, 'can_manage_video_chats', False) and bot_member.status != ChatMemberStatus.OWNER:
        raise PermissionError('The bot needs Manage video chats permission.')
    if chat.type != 'supergroup':
        raise ValueError('Administrator management requires a supergroup.')
    LOG.info('ADM60 authorize | operation=%s checks_elapsed=%.2fs',
             'promote' if promote else 'demote', time.monotonic() - started)
    return chat


async def _target(ext, update, args):
    """Numeric ID and replied user avoid synchronous SQLite registry lookups."""
    args = list(args or [])
    reply = getattr(update.effective_message, 'reply_to_message', None)
    user = getattr(reply, 'from_user', None) if reply else None
    if user:
        return int(user.id), (user.username or user.full_name), args
    if not args:
        raise ValueError('Reply to a member or supply their numeric ID.')
    ident, tail = str(args[0]), args[1:]
    if ident.isdecimal():
        uid = int(ident)
        if not 1 <= uid <= 2**63 - 1:
            raise ValueError('Invalid numeric user ID.')
        return uid, ident, tail
    # Preserve legacy username resolution without guessing IDs.
    return await ext._target(update, args)


async def _promote(ext, update, args):
    from .handlers import OWNER_ID
    from .moderation_ext_v625 import (
        ChatMemberStatus, TelegramError, BadRequest, Forbidden,
        limited_promote, admin_rights, title_safe, mention, html)
    chat = await _operator(ext, update, promote=True)
    uid, name, extra = await _target(ext, update, args)
    if uid in (ext.s.bot.id, OWNER_ID):
        raise PermissionError('This account cannot be promoted by this command.')
    title = title_safe(' '.join(extra) if extra else 'Admin')
    started = time.monotonic()
    member, existing = await asyncio.gather(
        ext.s.bot.get_chat_member(chat.id, uid, **_options()),
        asyncio.to_thread(ext._row, 'SELECT * FROM managed WHERE chat_id=? AND user_id=?', (chat.id, uid)))
    if member.status == ChatMemberStatus.OWNER:
        raise PermissionError('Cannot modify the group owner.')
    if member.status == ChatMemberStatus.ADMINISTRATOR:
        if existing is None:
            raise PermissionError('An existing administrator was not managed by Media Guard.')
        if not getattr(member, 'can_be_edited', False):
            raise PermissionError('Telegram does not allow editing this administrator.')
    rights = limited_promote({'can_manage_chat': True, 'can_manage_video_chats': True})
    former = limited_promote(admin_rights(member)) if member.status == ChatMemberStatus.ADMINISTRATOR else limited_promote({})
    try:
        result = await ext.s.bot.promote_chat_member(chat.id, uid, **rights, **_options())
    except TelegramError:
        LOG.warning('ADM60 promotion_response_unknown | target=%d; no automatic retry', uid, exc_info=True)
        raise
    if result is not True:
        raise RuntimeError('Telegram did not confirm administrator promotion.')
    try:
        await ext.s.bot.set_chat_administrator_custom_title(chat.id, uid, title, **_options())
    except (BadRequest, Forbidden):
        # A confirmed title rejection can be rolled back. Timeout is ambiguous:
        # do not repeat/undo a potentially completed remote operation.
        try:
            await ext.s.bot.promote_chat_member(chat.id, uid, **former, **_options())
        except TelegramError:
            LOG.exception('ADM60 | rollback_of_failed_title=uncertain target=%d', uid)
        raise
    except TelegramError:
        LOG.warning('ADM60 title_response_unknown | target=%d; no automatic retry', uid, exc_info=True)
        raise
    try:
        await asyncio.to_thread(ext._run,
            '''INSERT INTO managed(chat_id,user_id,is_tag_admin,flags,tag_title)
               VALUES(?,?,1,?,?) ON CONFLICT(chat_id,user_id)
               DO UPDATE SET is_tag_admin=1,flags=excluded.flags,tag_title=excluded.tag_title''',
            (chat.id, uid, '', title))
        stored = True
    except Exception:
        stored = False
        LOG.exception('ADM60 | remote_promoted=True registry_write=failed target=%d', uid)
    LOG.info('ADM60 confirmed | operation=promote target=%d duration=%.2fs db_saved=%s',
             uid, time.monotonic() - started, stored)
    try:
        await ext._say(update, f'{mention(uid, name)} Admin: {html.escape(title)}'
                       + ('' if stored else ' (registro local pendente)'), **_options())
    except TelegramError:
        LOG.warning('ADM60 reply_unconfirmed | operation=promote target=%d', uid, exc_info=True)


async def _managed_record_or_none(ext, chat_id, user_id):
    try:
        return await asyncio.to_thread(ext._row,
            'SELECT is_tag_admin FROM managed WHERE chat_id=? AND user_id=?', (chat_id, user_id))
    except sqlite3.OperationalError:
        # Telegram's live can_be_edited check remains authoritative for demotion.
        LOG.warning('ADM60 registry_read_unavailable; live Telegram permissions will decide')
        return None


async def _demote(ext, update, args):
    from .handlers import OWNER_ID
    from .moderation_ext_v625 import ChatMemberStatus, mention, limited_promote
    chat = await _operator(ext, update, promote=False)
    uid, name, rest = await _target(ext, update, args)
    if rest:
        raise ValueError('Use /unadm <ID> or /adm off <ID>.')
    if uid in (ext.s.bot.id, OWNER_ID, update.effective_user.id):
        raise PermissionError('This account cannot be demoted by this command.')
    started = time.monotonic()
    member, row = await asyncio.gather(
        ext.s.bot.get_chat_member(chat.id, uid, **_options()),
        _managed_record_or_none(ext, chat.id, uid))
    if member.status == ChatMemberStatus.OWNER:
        raise PermissionError('The group owner cannot be demoted.')
    if member.status != ChatMemberStatus.ADMINISTRATOR:
        raise ValueError('This user is not currently an administrator.')
    if not getattr(member, 'can_be_edited', False):
        raise PermissionError('Telegram does not allow this bot to demote the specified administrator.')
    # New: allow owner-authorized demotion of a Telegram-editable admin even if
    # old 'managed' SQLite record is absent. Never touch /g rights.
    recorded = bool(row and row['is_tag_admin'])
    LOG.info('ADM60 authorized_demote | target=%d registry_managed=%s telegram_editable=True', uid, recorded)
    from .moderation_ext_v625 import TelegramError
    try:
        result = await ext.s.bot.promote_chat_member(
            chat_id=chat.id, user_id=uid, **limited_promote({}), **_options())
    except TelegramError:
        LOG.warning('ADM60 demotion_response_unknown | target=%d; no automatic retry', uid, exc_info=True)
        raise
    if result is not True:
        raise RuntimeError('Telegram did not confirm administrator demotion.')
    if recorded:
        try:
            await asyncio.to_thread(ext._run,
                'UPDATE managed SET is_tag_admin=0,tag_title=? WHERE chat_id=? AND user_id=?',
                ('', chat.id, uid))
        except Exception:
            LOG.exception('ADM60 | remote_demoted=True registry_write=failed target=%d', uid)
    LOG.info('ADM60 confirmed | operation=demote target=%d duration=%.2fs registry_managed=%s',
             uid, time.monotonic() - started, recorded)
    try:
        await ext._say(update, f'{mention(uid, name)} Removed as admin', **_options())
    except TelegramError:
        LOG.warning('ADM60 reply_unconfirmed | operation=demote target=%d', uid, exc_info=True)


async def admin_command(self, update, context):
    args = list(getattr(context, 'args', None) or [])
    if args and str(args[0]).lower() in ('off', 'remove', 'remover'):
        await self._execute(update, lambda: _demote(self, update, args[1:]))
    else:
        await self._execute(update, lambda: _promote(self, update, args))


async def unadmin_command(self, update, context):
    await self._execute(update, lambda: _demote(self, update, getattr(context, 'args', None) or []))


def install_overrides(extension):
    """Bind before legacy install() adds handlers. No additional polling or handlers."""
    if getattr(extension, '_adm60_installed', False):
        return
    for name in ('_execute', '_group', '_target', '_row', '_run', '_say', 'install'):
        if not callable(getattr(extension, name, None)):
            raise RuntimeError('ADM60: incompatible moderation extension; SAFE STOP')
    extension.tag_admin = MethodType(admin_command, extension)
    extension.unadmin = MethodType(unadmin_command, extension)
    extension._adm60_installed = True
    LOG.info('ADM60 enabled | native_admin_commands=adm,unadm | max_parallel_permission_checks=2')
