"""Read-only capability probes. Registration does not imply an end-to-end test."""
from __future__ import annotations

import asyncio
import html
import importlib.util
import shutil
import time

from .presentation import card

VOICE = frozenset({'play', 'screen', 'pause', 'resume', 'skip', 'stop', 'volume', 'call', 'callhealth', 'queue', 'nowplaying', 'playtime'})
ADMIN = frozenset({'ban','unban','mute','unmute','kick','adm','unadm','tag','grant','ungrant',
    'del','purge','panel','guard','warn','unwarn','warnings','pin','unpin','lock','unlock',
    'rules','note','rights','access','audit','reports','errors','report','automation','delc',
    'types','antidelete','glock','gunlock','modules','ginfo','admins'})
OWNER = frozenset({'p','source','incidents','incident','beconfig','logs','log','pulse','cache','filecheck','storage','cleanup',
    'mtproto','mtprotoadd','mtprotoassign','tcover','dcover','flogo','screencover','shipcover','wcover','xpcover','giftorders'})
RIGHTS = {
    'ban':'can_restrict_members', 'unban':'can_restrict_members',
    'mute':'can_restrict_members', 'unmute':'can_restrict_members', 'kick':'can_restrict_members',
    'glock':'can_restrict_members', 'gunlock':'can_restrict_members',
    'pin':'can_pin_messages', 'unpin':'can_pin_messages',
    'del':'can_delete_messages','purge':'can_delete_messages','delc':'can_delete_messages',
    'guard':'can_delete_messages','adm':'can_promote_members','unadm':'can_promote_members',
}


def status(member):
    return str(getattr(member, 'status', ''))


def is_admin(member):
    return status(member) in ('administrator', 'creator')


def has_right(member, right):
    return status(member) == 'creator' or (is_admin(member) and bool(getattr(member, right, False)))


_registry = [None, None]


def registered(app):
    """Command name -> [(group, handler)]. Read on every update, so cached until the
    handler table changes (handlers are added at boot; the key catches later edits)."""
    key = (id(app), tuple((len(hs), id(hs[-1]) if hs else 0) for hs in app.handlers.values()))
    if _registry[0] == key:
        return _registry[1]
    result = _scan(app)
    _registry[0], _registry[1] = key, result
    return result


def _scan(app):
    result = {}
    for group, handlers in sorted(app.handlers.items()):
        for handler in handlers:
            for name in getattr(handler, 'commands', ()):
                result.setdefault(str(name).lower(), []).append((group, handler))
    return result


async def probe(runtime, chat_id):
    async with asyncio.timeout(20):
        group, member = await asyncio.gather(
            runtime.bot.get_chat(chat_id, read_timeout=8, connect_timeout=5, pool_timeout=4),
            runtime.bot.get_chat_member(chat_id, runtime.bot.id, read_timeout=8, connect_timeout=5, pool_timeout=4))
    if group.type not in ('group', 'supergroup'):
        raise ValueError('use a group identifier')
    if not is_admin(member):
        raise PermissionError('add behanc as a group administrator first')
    inventory = registered(runtime.app)
    primary = int(getattr(getattr(getattr(runtime.s, 'voice', None), 'cfg', None), 'chat_id', 0) or 0)
    ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
    voice = getattr(runtime.s, 'voice', None)
    config = getattr(voice, 'cfg', None)
    voice_ready = bool(chat_id == primary and getattr(config, 'ready', False) and ffmpeg and ffprobe)
    rows = []
    for name in sorted(inventory):
        state, reason = 'registered', 'handler installed; runs under its own permission and dependency checks'
        if name in VOICE and not voice_ready:
            state, reason = 'unavailable', 'no configured native call in this group' if chat_id != primary else 'call credentials or ffmpeg unavailable'
        elif name in RIGHTS and not has_right(member, RIGHTS[name]):
            state, reason = 'permission required', RIGHTS[name]
        elif name in OWNER:
            state, reason = 'owner only', 'private owner access or existing owner gate'
        rows.append({'command': name, 'state': state, 'reason': reason,
                     'handler_groups': [g for g, _ in inventory[name]]})
    report = {'chat_id': int(chat_id), 'title': group.title or str(chat_id),
              'checked_at': int(time.time()), 'probe': 'read-only; no synthetic posts or moderation actions',
              'registered_commands': len(rows), 'commands': rows,
              'bot_rights': {k: has_right(member, k) for k in sorted(set(RIGHTS.values()) | {'can_manage_video_chats'})},
              'media': {k: True for k in ('text', 'photo', 'video', 'audio', 'document', 'poll')},
              'dependencies': {'ffmpeg': bool(ffmpeg), 'ffprobe': bool(ffprobe)},
              'voice_configured': voice_ready,
              'voice_live': 'not tested',
              'privacy_mode': getattr(runtime.bot, 'can_read_all_group_messages', None),
              'native_moderation_scope': 'primary only' if getattr(runtime.s, 'sentinel51', None) and chat_id != primary else 'installed module scope'}
    await runtime.store.capabilities(chat_id, report)
    return report


def summary(report):
    rights = report['bot_rights']
    missing = [k.removeprefix('can_').replace('_', ' ') for k, v in rights.items() if not v]
    states = report['commands']
    available = sum(r['state'] == 'registered' for r in states)
    return card('group access verified', html.escape(report['title']),
        f'{report["registered_commands"]} commands indexed\n{available} registered without a missing bot right',
        'text, photo, video, audio, files and polls permitted for this administrator bot',
        'call transport configured; live playback requires a call test' if report['voice_configured'] else 'call transport unavailable in this group',
        'permissions to complete\n' + '\n'.join(missing) if missing else 'all inspected administrator rights are present',
        'use access for the complete module check. scheduled publications keep their current settings.')
