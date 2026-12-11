"""Commands /d, /mcover and /icover for the isolated XP subsystem.

Caller supplies XPController instance as the first argument via functools.partial.
The Telegram user identity is never inferred from display names.
"""
from __future__ import annotations
import asyncio
import html
import logging
import re
import time
from functools import partial
from .w_cover import W_COVER_ADMIN_ID
from .top3_v624 import render_top3
from .cover_v624 import load_cover, has_cover, change_cover
from .photo_delivery_v6132 import deliver_photo

LOG=logging.getLogger('media_guard.xp.podium')


def is_owner(update) -> bool:
    return bool(update.effective_user and int(update.effective_user.id)==W_COVER_ADMIN_ID)


async def resolve_member(controller, update, token: str) -> int:
    """Resolve group reply, known @username or numeric ID, never arbitrary names."""
    chat_id=int(update.effective_chat.id)
    reply=getattr(update.effective_message, 'reply_to_message', None)
    if token.casefold() in ('m','reply','member'):
        user=getattr(reply,'from_user',None)
        if not user or getattr(user,'is_bot',False):
            raise ValueError('Reply to the member with /icover m URL')
        user_id=int(user.id)
    elif re.fullmatch(r'@[A-Za-z0-9_]{5,32}',token):
        handle=token[1:]
        async with controller.db.db.execute(
            'SELECT user_id FROM xp_users WHERE chat_id=? AND username=? COLLATE NOCASE ORDER BY last_at DESC LIMIT 1',
            (chat_id,handle)) as cur:
            record=await cur.fetchone()
        if record is None:
            raise ValueError('This username has no XP profile in this group')
        user_id=int(record[0])
    elif re.fullmatch(r'[1-9][0-9]{0,18}',token):
        user_id=int(token)
    else:
        raise ValueError('Use all, m (by reply), @username or numeric Telegram ID')
    # Reply members may have no XP yet: covers can be set before they gain XP.
    if token.casefold() not in ('m','reply','member'):
        record=await controller.db.user(chat_id,user_id)
        if not record:
            raise ValueError('This member is not yet registered in group XP')
    return user_id


async def top3(controller,update,context):
        # RANK44_REFERENCE_GLASS: existing routing, immutable reference plate.
        from ..rankings_glass_v62844.integration import top3
        return await top3(controller,update,context)


async def mcover(controller, update, context):
    """Owner changes the optional transparent emblem above Top 3."""
    try:
        controller.group_only(update)
        if not is_owner(update):
            raise PermissionError('Only the configured owner can change covers')
        args=context.args or []
        if not args or args[0].casefold() in ('status','show'):
            saved=await asyncio.to_thread(has_cover,controller.service.config.data_dir,kind='logo')
            return await controller.tell(update,'Top 3 logo: configured' if saved else 'Top 3 logo: not configured')
        if len(args)!=1:
            raise ValueError('Use /mcover URL|remove|status')
        updated=await change_cover(controller.service,kind='logo',url=args[0])
        await controller.tell(update,'Top 3 logo updated' if updated else 'Top 3 logo removed')
    except (PermissionError,ValueError) as exc:
        await controller.tell(update,html.escape(str(exc)))
    except Exception as exc:
        LOG.warning('mcover failed: %s',type(exc).__name__)
        await controller.tell(update,'Unable to validate the logo image.')


async def icover(controller, update, context):
    """Owner manages a global level banner and group-specific user overrides."""
    try:
        controller.group_only(update)
        if not is_owner(update):
            raise PermissionError('Only the configured owner can change covers')
        args=context.args or []
        if not args:
            raise ValueError('Use /icover all URL|remove|status or reply with /icover m URL')
        target=args[0].casefold()
        if target=='all':
            kind='all'; user_id=None
        else:
            kind='member'
            user_id=await resolve_member(controller,update,args[0])
        if len(args)==1 or args[1].casefold() in ('status','show'):
            saved=await asyncio.to_thread(has_cover,controller.service.config.data_dir,
                                          kind=kind,chat_id=update.effective_chat.id,user_id=user_id)
            label='Global level banner' if kind=='all' else 'Personal level banner'
            return await controller.tell(update,f'{label}: '+('configured' if saved else 'not configured'))
        if len(args)!=2:
            raise ValueError('Use /icover all URL|remove or /icover m URL by reply')
        updated=await change_cover(controller.service,kind=kind,url=args[1],
                                   chat_id=update.effective_chat.id,user_id=user_id)
        label='Global level banner' if kind=='all' else 'Personal level banner'
        await controller.tell(update,f'{label} '+('saved' if updated else 'removed'))
    except (PermissionError,ValueError) as exc:
        await controller.tell(update,html.escape(str(exc)))
    except Exception as exc:
        LOG.warning('icover failed: %s',type(exc).__name__)
        await controller.tell(update,'Unable to validate the background image.')
