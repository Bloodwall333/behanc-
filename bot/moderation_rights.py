"""One answer to "may this user do X here, and if not why".

Every moderation command, button and the ban transport gate goes through Rights.
Who may do what:
  owner (OWNER_ID) and the group creator: everything, including giving rights
  a Telegram admin: only what Telegram itself lets them do (ban users / delete messages)
  a member with a /g right: exactly that right, never on admins, the bot, the owner or other staff
A mute right never opens a ban. Grants are read from the database on every use, so
/ung works at once.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

from telegram.error import BadRequest

GRANTS = ('mute', 'ban', 'warn', 'delete')
DOES = {'mute': 'mute', 'ban': 'ban', 'warn': 'warn', 'delete': 'delete messages', 'settings': 'change these settings'}
NATIVE = {'mute': 'can_restrict_members', 'ban': 'can_restrict_members', 'warn': 'can_restrict_members',
          'delete': 'can_delete_messages', 'settings': 'can_restrict_members'}
# Warning is the mildest tool: whoever may mute or ban may also warn.
COVERED_BY = {'mute': ('mute',), 'ban': ('ban',), 'warn': ('warn', 'mute', 'ban'), 'delete': ('delete',)}
BOT_NEEDS = {'can_restrict_members': 'ban users', 'can_delete_messages': 'delete messages'}
# These commands ask Rights themselves and explain a refusal. Older gates that only know
# Telegram administrators must let them through, or a /g right is refused before it is read.
SELF_CHECKED = frozenset({'k', 'ban', 'kick', 'unban', 'm', 'mute', 'unmute', 'rm', 'warn', 'unwarn', 'warnings',
                          'g', 'ung', 'mod', 'z'})
ADMIN = ('administrator', 'creator', 'owner')
CREATOR = ('creator', 'owner')

_approved_bans: ContextVar[frozenset] = ContextVar('behanc_approved_bans', default=frozenset())


class Denied(PermissionError):
    """A refusal written for the member: what is missing, then how to get it."""


def status_of(member) -> str:
    value = getattr(member, 'status', '')
    return str(getattr(value, 'value', value)).lower()


@contextmanager
def approved_ban(chat_id, user_id):
    """The transport gate lets a ban through only inside this block, for this pair."""
    token = _approved_bans.set(_approved_bans.get() | {(int(chat_id), int(user_id))})
    try:
        yield
    finally:
        _approved_bans.reset(token)


def ban_is_approved(chat_id, user_id) -> bool:
    return (chat_id, user_id) in _approved_bans.get()


class Rights:
    def __init__(self, bot, read_grants, owner_id):
        self.bot, self.read_grants, self.owner_id = bot, read_grants, int(owner_id or 0)

    async def grants(self, chat_id, user_id):
        return set(await asyncio.to_thread(self.read_grants, chat_id, user_id))

    async def level(self, chat_id, user_id, action):
        """'owner', 'creator', 'admin' or 'grant'; None when the answer is no."""
        if self.owner_id and user_id == self.owner_id:
            return 'owner'
        if action in COVERED_BY and await self.grants(chat_id, user_id) & set(COVERED_BY[action]):
            return 'grant'
        member = await self.bot.get_chat_member(chat_id, user_id)
        if status_of(member) in CREATOR:
            return 'creator'
        if action in NATIVE and status_of(member) == 'administrator' and getattr(member, NATIVE[action], False):
            return 'admin'
        return None

    async def require(self, update, action):
        chat, user = update.effective_chat, update.effective_user
        message = getattr(update, 'effective_message', None)
        # On a button press the message is the bot's own; only the presser matters.
        posted_as = None if getattr(update, 'callback_query', None) else getattr(message, 'sender_chat', None)
        if user is None or posted_as:
            raise Denied("u're posting as a group or channel, so i can't tell who u are\n\n"
                         'turn off anonymous and send it again')
        level = await self.level(chat.id, user.id, action)
        if level == 'grant' and getattr(update, 'callback_query', None):
            # Writing needs membership; pressing an old button in a public group does not.
            if status_of(await self.bot.get_chat_member(chat.id, user.id)) in ('left', 'kicked', 'banned'):
                level = None
        if level:
            return level
        if action == 'grant':
            raise Denied('only the group owner can give or take rights')
        if action == 'settings':
            raise Denied('only admins who can ban users can change these settings')
        who = f'@{user.username}' if getattr(user, 'username', None) else str(user.id)
        raise Denied(f"u don't have the right to {DOES[action]} here\n\n"
                     f'the group owner can give it to u with /g {action} {who}')

    async def require_bot(self, chat_id, action):
        me = await self.bot.get_chat_member(chat_id, self.bot.id)
        if status_of(me) not in ADMIN:
            raise Denied("i'm not an admin here\n\nmake me one and try again")
        need = NATIVE.get(action)
        if need and status_of(me) not in CREATOR and not getattr(me, need, False):
            raise Denied(f'i need the "{BOT_NEEDS[need]}" admin right for that')
        return me

    async def check_target(self, chat_id, level, actor_id, target_id):
        """Return the target's membership, or say why this actor can't touch them."""
        if target_id == self.bot.id:
            raise Denied("that's me... no")
        if target_id == actor_id:
            raise Denied("that's u... pick someone else")
        if target_id == self.owner_id:
            raise Denied("that's my owner... no")
        try:
            member = await self.bot.get_chat_member(chat_id, target_id)
        except BadRequest:
            raise Denied("couldn't find that member here\n\nreply to one of their messages instead") from None
        if status_of(member) in ADMIN:
            raise Denied("they're an admin of this group, and i can't touch admins")
        if level == 'grant' and await self.grants(chat_id, target_id):
            raise Denied("they're staff too\n\nonly the group owner or an admin can do that to them")
        return member
