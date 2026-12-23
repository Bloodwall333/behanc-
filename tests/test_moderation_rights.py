"""Role x command, through the real handlers and the real ban transport gate."""
import asyncio
import sqlite3
from types import SimpleNamespace as NS

import pytest
from telegram import Update
from telegram.ext import ApplicationHandlerStop

from bot import handlers
from bot.behanc_guard_v62949.runtime import Security
from bot.moderation_ext_v625 import ModerationExtension

CHAT, BOT, OWNER = -100500, 7, 900
CREATOR, FULL, RANK, MUTER, BANNER, WARNER, CLEANER, MEMBER, VICTIM, BANNED, MUTED = range(101, 112)
ADMINS = {FULL: dict(can_restrict_members=True, can_delete_messages=True), RANK: {}, BOT: dict(
    can_restrict_members=True, can_delete_messages=True)}
STATUS = {CREATOR: 'creator', BANNED: 'kicked', MUTED: 'restricted', **dict.fromkeys(ADMINS, 'administrator')}


class Bot:
    id = BOT

    def __init__(self):
        self.did, self.said, self.names, self.sent = [], [], {}, 0
        self.gate = Security.__new__(Security)
        self.gate.blocked_ban = 0

    async def get_chat_member(self, chat, uid, **_):
        return NS(status=STATUS.get(uid, 'member'), **ADMINS.get(uid, {}),
                  user=NS(id=uid, is_bot=uid == BOT, username=self.names.get(uid, f'user{uid}'), full_name=f'U{uid}'))

    async def ban_chat_member(self, chat, uid, **kw):
        await self.gate._outgoing('banChatMember', dict(chat_id=chat, user_id=uid))
        self.did.append(('ban', uid))

    async def unban_chat_member(self, chat, uid, only_if_banned=None):
        await self.gate._outgoing('unbanChatMember', dict(chat_id=chat, user_id=uid, only_if_banned=only_if_banned))
        self.did.append(('unban' if only_if_banned else 'kick', uid))

    async def restrict_chat_member(self, chat, uid, permissions, **kw):
        self.did.append(('mute' if not permissions.can_send_messages else 'unmute', uid))

    async def delete_message(self, chat, mid, **_):
        self.did.append(('delete', mid))

    async def get_chat(self, chat):
        return NS(permissions=None)

    async def send_message(self, chat_id, text, **_):
        self.sent += 1
        self.said.append(text)
        return NS(message_id=9000 + self.sent)


@pytest.fixture
def ext(tmp_path, monkeypatch):
    monkeypatch.setattr(handlers, 'OWNER_ID', OWNER)
    ext = ModerationExtension(NS(bot=Bot(), config=NS(data_dir=tmp_path)))
    for uid, right in ((MUTER, 'mute'), (BANNER, 'ban'), (WARNER, 'warn'), (CLEANER, 'delete')):
        ext.set_delegation(CHAT, uid, right, CREATOR)
    return ext


def person(uid):
    return dict(id=uid, is_bot=False, first_name=f'U{uid}', username=f'user{uid}')


def send(ext, handler, uid, args='', reply=None, **extra):
    chat = dict(id=CHAT, type='supergroup', title='g')
    message = dict(message_id=50, date=0, chat=chat, **{'from': person(uid)}, text='/x ' + args, **extra)
    if reply:
        message['reply_to_message'] = reply if isinstance(reply, dict) else dict(
            message_id=40, date=0, chat=chat, **{'from': person(reply)}, text='hi')
    update = Update.de_json(dict(update_id=1, message=message), None)
    update.message._unfreeze()
    update.message.date = None
    update.message.set_bot(ext.s.bot)
    ext.s.bot.did.clear(), ext.s.bot.said.clear()
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(handler(update, NS(args=args.split())))
    assert ext.s.bot.said or ext.s.bot.did, 'a command must never go unanswered'
    return ext.s.bot


ALL = {'ban', 'kick', 'unban', 'mute', 'unmute', 'remove_message'}
BANS, MUTES = {'ban', 'kick', 'unban'}, {'mute', 'unmute'}
MAY = {OWNER: ALL, CREATOR: ALL, FULL: ALL, RANK: set(), MUTER: MUTES, BANNER: BANS, WARNER: set(),
       CLEANER: {'remove_message'}, MEMBER: set()}
RESULT = dict(ban='ban', kick='kick', unban='unban', mute='mute', unmute='unmute', remove_message='delete')


@pytest.mark.parametrize('role', MAY)
@pytest.mark.parametrize('command', sorted(ALL))
def test_role_by_command(ext, role, command):
    target = dict(unban=BANNED, unmute=MUTED).get(command, VICTIM)
    bot = send(ext, getattr(ext, command), role, reply=target)
    if command in MAY[role]:
        assert [d[0] for d in bot.did] == [RESULT[command]]
    else:
        assert not bot.did
        right = 'delete' if command == 'remove_message' else 'ban' if command in BANS else 'mute'
        assert f'/g {right} @user{role}' in bot.said[0]


@pytest.mark.parametrize('command', ['ban', 'kick', 'mute'])
@pytest.mark.parametrize('target', [CREATOR, FULL, OWNER, BOT, WARNER, BANNER, MUTER])
def test_a_delegate_never_reaches_staff(ext, command, target):
    actor = MUTER if command == 'mute' else BANNER
    assert not send(ext, getattr(ext, command), actor, reply=target).did


def test_owner_may_act_on_a_delegate(ext):
    assert send(ext, ext.ban, CREATOR, reply=MUTER).did == [('ban', MUTER)]


def test_only_the_owner_grants_and_revoking_is_immediate(ext):
    for actor in (FULL, BANNER, MEMBER):
        send(ext, ext.grant, actor, 'ban', reply=MEMBER)
        assert ext.delegated_actions(CHAT, MEMBER) == ()
    send(ext, ext.grant, CREATOR, 'mute ban', reply=MEMBER)
    assert set(ext.delegated_actions(CHAT, MEMBER)) == {'mute', 'ban'}
    assert send(ext, ext.ban, MEMBER, reply=VICTIM).did == [('ban', VICTIM)]
    send(ext, ext.ungrant, CREATOR, 'ban', reply=MEMBER)
    assert not send(ext, ext.ban, MEMBER, reply=VICTIM).did
    assert send(ext, ext.mute, MEMBER, reply=VICTIM).did == [('mute', VICTIM)]
    send(ext, ext.grant, CREATOR, 'staff', reply=MEMBER)
    assert len(ext.delegated_actions(CHAT, MEMBER)) == 4


def test_a_ban_without_approval_is_stopped_at_the_transport(ext):
    for call in (ext.s.bot.ban_chat_member(CHAT, VICTIM), ext.s.bot.unban_chat_member(CHAT, VICTIM)):
        with pytest.raises(PermissionError):
            asyncio.run(call)
    assert not ext.s.bot.did


def test_naming_the_target(ext):
    ext.save_user(CHAT, NS(id=VICTIM, username='ana', full_name='Ana'))
    ext.s.bot.names[VICTIM] = 'ana'
    # The name in the command wins over the replied message.
    assert send(ext, ext.mute, MUTER, '@ana 10m', reply=MEMBER).did == [('mute', VICTIM)]
    # A forum topic's header is not a reply to its creator.
    header = dict(message_id=3, date=0, chat=dict(id=CHAT, type='supergroup'), **{'from': person(MEMBER)},
                  forum_topic_created=dict(name='t', icon_color=1))
    assert send(ext, ext.mute, MUTER, reply=header).said[0].startswith('who?')
    # The @username moved to another account.
    ext.s.bot.names[VICTIM] = 'ana_new'
    ext.save_user(CHAT, NS(id=VICTIM, username='ana', full_name='Ana'))
    bot = send(ext, ext.mute, MUTER, '@ana')
    assert not bot.did and 'changed hands' in bot.said[0]


def test_tapped_name_without_username(ext):
    entity = dict(type='text_mention', offset=3, length=8, user=dict(person(VICTIM), username=None))
    assert send(ext, ext.mute, MUTER, 'Ana Lima 10m', entities=[entity]).did == [('mute', VICTIM)]


def test_anonymous_admin_is_told_why(ext):
    bot = send(ext, ext.mute, 1087968824, reply=VICTIM, sender_chat=dict(id=CHAT, type='supergroup'))
    assert not bot.did and 'anonymous' in bot.said[0]


def test_repeated_refusal_is_answered_and_replaces_the_old_one(ext, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr('bot.moderation_ext_v625.time.monotonic', lambda: clock[0])
    send(ext, ext.ban, MEMBER, reply=VICTIM)
    clock[0] += 10
    bot = send(ext, ext.ban, MEMBER, reply=VICTIM)
    assert len(bot.said) == 1 and bot.did == [('delete', 9001)]


@pytest.mark.parametrize('uid,data,done', [
    (BANNER, f'unban:{BANNED}', 'unban'), (MUTER, f'unban:{BANNED}', None), (MUTER, f'unmute:{MUTED}', 'unmute'),
    (MEMBER, f'unmute:{MUTED}', None), (MUTED, f'unmute:{MUTED}', None), (CREATOR, f'unban:{BANNED}', 'unban')])
def test_buttons_follow_the_same_rule(ext, uid, data, done):
    answers = []

    async def answer(text, **kw): answers.append(text)
    async def edit(**kw): pass
    query = NS(data='mgmod:' + data, answer=answer, edit_message_reply_markup=edit)
    update = NS(callback_query=query, effective_chat=NS(id=CHAT, type='supergroup'),
                effective_user=NS(id=uid, username='x'), effective_message=NS(sender_chat=NS(id=CHAT)))
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(ext.callback(update, None))
    assert [d[0] for d in ext.s.bot.did] == ([done] if done else []) and answers


def test_old_grant_table_is_migrated_with_its_rows(tmp_path):
    con = sqlite3.connect(tmp_path / 'mod_v625.sqlite3')
    con.executescript('''CREATE TABLE delegated_rights (chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('mute','ban','delete')), granted_by INTEGER NOT NULL,
        granted_at INTEGER NOT NULL, PRIMARY KEY(chat_id,user_id,action));
        INSERT INTO delegated_rights VALUES(-1,5,'mute',9,77),(-1,5,'ban',9,78);''')
    con.commit(), con.close()
    for _ in range(2):  # the second start finds nothing left to do
        ext = ModerationExtension(NS(bot=Bot(), config=NS(data_dir=tmp_path)))
        assert ext.delegated_actions(-1, 5) == ('ban', 'mute')
    ext.set_delegation(-1, 5, 'warn', 9)
    assert ext._row('SELECT granted_at FROM delegated_rights WHERE action=?', ('ban',))[0] == 78


@pytest.mark.parametrize('uid,ok', [(CREATOR, 1), (FULL, 1), (WARNER, 1), (MUTER, 1), (BANNER, 1), (CLEANER, 0),
                                    (RANK, 0), (MEMBER, 0)])
def test_warn_uses_the_same_rule(ext, uid, ok):
    from bot.behanc_v62862.commands import Commands, PublicError
    commands = Commands(NS(s=NS(moderation_v625=ext), allowed=lambda chat: True))
    update = NS(effective_chat=NS(id=CHAT, type='supergroup'), effective_user=NS(id=uid, username='x'),
                effective_message=NS(sender_chat=None))
    call = commands.staff(update, 'warn', VICTIM)
    if ok:
        asyncio.run(call)
    else:
        with pytest.raises(PublicError, match='/g warn @x'):
            asyncio.run(call)


async def test_username_dropped_and_ex_staff_buttons(ext):
    from bot.moderation_rights import Denied
    ext.s.bot.names[VICTIM] = None                       # dropped the name; someone else may own it now
    with pytest.raises(ValueError):
        await ext._same_username(CHAT, VICTIM, 'user109')
    press = NS(effective_chat=NS(id=CHAT), effective_user=NS(id=BANNED, username='x'), callback_query=NS())
    ext.set_delegation(CHAT, BANNED, 'mute', CREATOR)
    with pytest.raises(Denied):
        await ext.rights.require(press, 'mute')
