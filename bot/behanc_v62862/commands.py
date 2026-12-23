"""Useful, scoped commands. No external identity enrichment or account sessions."""
from __future__ import annotations

import asyncio
import html
import json
import re
import secrets
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import ChatPermissions, ReplyParameters
from telegram.ext import ApplicationHandlerStop

from . import VERSION
from .capabilities import ADMIN, OWNER, VOICE, has_right, is_admin, probe, registered, summary
from .presentation import card, short
from ..moderation_rights import Denied


class PublicError(Exception):
    """Only developer-authored, safe-to-display validation messages use this type."""


DESCRIPTIONS = {
    'help': 'browse available commands', 'p': 'authorize and inspect a group',
    'v': 'send a profile photo', 'ivm': 'inspect an accessible telegram profile',
    'ginfo': 'view current group information', 'admins': 'view group administrators',
    'rights': 'check administrator permissions', 'access': 'inspect group module access',
    'modules': 'inspect group module access', 'warn': 'record a member warning',
    'unwarn': 'remove the latest active warning', 'warnings': 'view member warnings',
    'note': 'save or retrieve a group note', 'rules': 'view or edit group rules',
    'pin': 'pin the replied message', 'unpin': 'unpin the replied message',
    'glock': 'restrict media, links or polls', 'gunlock': 'restore a saved group restriction',
    'audit': 'view recent group administration actions',
    'incidents': 'view the local incident index', 'incident': 'inspect an incident reference',
    'source': 'view behanc source identity', 'pick': 'choose between options',
    'vote': 'create a group poll', 'riddle': 'start a short logic challenge',
    'callhealth': 'view the current local call state', 'queue': 'view the current music queue',
    'nowplaying': 'view the current track',
}
NAMES = tuple(DESCRIPTIONS)
_KEY = re.compile(r'[a-z0-9_]{1,32}')
_ID = re.compile(r'[1-9][0-9]{0,18}')
_GROUP = re.compile(r'-[1-9][0-9]{4,18}')
_PERMISSIONS = {
    'media': ('can_send_audios', 'can_send_documents', 'can_send_photos', 'can_send_videos',
              'can_send_video_notes', 'can_send_voice_notes', 'can_send_other_messages'),
    'links': ('can_add_web_page_previews',), 'polls': ('can_send_polls',),
}
RIDDLES = (
    ('what gets wetter while it dries?', ('a towel', 'a candle', 'a mirror'), 0),
    ('what has keys but opens no locks?', ('a piano', 'a drawer', 'a clock'), 0),
    ('what becomes larger when you remove something from it?', ('a hole', 'a shadow', 'a bottle'), 0),
    ('what can travel around the world while staying in a corner?', ('a stamp', 'a coin', 'a compass'), 0),
    ('what belongs to you but other people use more than you?', ('your name', 'your shoes', 'your chair'), 0),
    ('what has a neck but no head?', ('a bottle', 'a mountain', 'a spoon'), 0),
    ('what has many teeth but cannot bite?', ('a comb', 'a drum', 'a belt'), 0),
    ('what has hands but cannot clap?', ('a clock', 'a table', 'a window'), 0),
    ('what must be broken before it can be used?', ('an egg', 'a pen', 'a coin'), 0),
    ('what can fill a room without taking up physical space?', ('light', 'sand', 'water'), 0),
    ('what goes up but never comes down?', ('your age', 'a kite', 'a balloon'), 0),
    ('what can you catch but cannot throw?', ('a cold', 'a ball', 'a stone'), 0),
    ('what has one eye but cannot see?', ('a needle', 'a book', 'a ladder'), 0),
    ('what has a thumb and four fingers but is not alive?', ('a glove', 'a leaf', 'a fork'), 0),
    ('what comes once in a minute, twice in a moment and never in a thousand years?', ('the letter m', 'the letter n', 'the letter t'), 0),
    ('what can run but has no legs?', ('a river', 'a bridge', 'a mountain'), 0),
    ('what has cities and roads but no people or cars?', ('a map', 'a calendar', 'a mirror'), 0),
    ('what has a head and a tail but no body?', ('a coin', 'a spoon', 'a glass'), 0),
    ('what can you keep after giving it to someone?', ('your word', 'a key', 'a ticket'), 0),
    ('what disappears as soon as you say its name?', ('silence', 'a shadow', 'a cloud'), 0),
)


def stamp(value):
    return datetime.fromtimestamp(value, ZoneInfo('America/Bahia')).strftime('%d/%m %H:%M')


class Commands:
    def __init__(self, runtime):
        self.r = runtime
        self.last_riddle = {}

    def owner_dm(self, update):
        chat, user = update.effective_chat, update.effective_user
        if not chat or not user or chat.type != 'private' or chat.id != user.id or user.id != self.r.owner:
            raise PublicError('this command is available in the private owner chat')

    def group(self, update):
        chat = update.effective_chat
        if not chat or chat.type not in ('group', 'supergroup') or not self.r.allowed(chat.id):
            raise PublicError('use this command in an authorized group')
        return chat

    async def admin(self, update, right=None):
        chat = self.group(update)
        user, message = update.effective_user, update.effective_message
        if not user or getattr(message, 'sender_chat', None):
            raise PublicError('use an identifiable administrator account')
        async with asyncio.timeout(15):
            actor, bot = await asyncio.gather(
                self.r.bot.get_chat_member(chat.id, user.id, read_timeout=8, connect_timeout=5, pool_timeout=4),
                self.r.bot.get_chat_member(chat.id, self.r.bot.id, read_timeout=8, connect_timeout=5, pool_timeout=4))
        if not is_admin(actor):
            raise PublicError('a group administrator is required')
        if right and not has_right(actor, right):
            raise PublicError('your administrator account needs ' + right.removeprefix('can_').replace('_', ' '))
        if not is_admin(bot) or (right and not has_right(bot, right)):
            raise PublicError('behanc needs administrator access' + (' with ' + right.removeprefix('can_').replace('_', ' ') if right else ''))
        return chat

    async def staff(self, update, action, uid=None):
        """Same rule as /m and /k: admins with the right, or members who got it with /g."""
        chat = self.group(update)
        rights = self.r.s.moderation_v625.rights
        try:
            level = await rights.require(update, action)
            await rights.require_bot(chat.id, action)
            if uid is not None:
                await rights.check_target(chat.id, level, update.effective_user.id, uid)
        except Denied as exc:
            raise PublicError(str(exc)) from None
        return chat

    async def target(self, update, args, *, self_default=False):
        args = list(args)
        message = update.effective_message
        reply = getattr(message, 'reply_to_message', None)
        target = getattr(reply, 'from_user', None) if reply else None
        if args and _ID.fullmatch(args[0]):
            uid = int(args.pop(0))
            if uid > 2**63-1:
                raise PublicError('use a valid numeric user identifier')
            return uid, args
        if args and args[0].startswith('@'):
            # This registry is explicitly scoped to the current group, never a global identity database.
            ext = getattr(self.r.s, 'moderation_v625', None)
            if not ext or not re.fullmatch(r'@[A-Za-z0-9_]{3,32}', args[0]):
                raise PublicError('reply to the member or provide their numeric identifier')
            chat = self.group(update)
            row = await asyncio.to_thread(ext._row,
                'SELECT user_id FROM known WHERE chat_id=? AND username=? COLLATE NOCASE ORDER BY last_seen DESC LIMIT 1',
                (chat.id, args[0][1:]))
            if not row:
                raise PublicError('this username has not been observed here. reply to a message from that member')
            return int(row['user_id']), args[1:]
        if target:
            return int(target.id), args
        if self_default and update.effective_user:
            return int(update.effective_user.id), args
        raise PublicError('reply to a member or provide their numeric identifier')

    async def member(self, chat_id, uid):
        member = await self.r.bot.get_chat_member(chat_id, uid, read_timeout=8, connect_timeout=5, pool_timeout=4)
        if str(member.status) in ('left', 'kicked') or (str(member.status) == 'restricted' and not getattr(member, 'is_member', False)):
            raise PublicError('this account is not an accessible member of this group')
        return member

    async def confirmed_audit(self, chat_id, actor, action, target=None, detail=''):
        try:
            await self.r.store.audit(chat_id, actor, action, target, detail)
            return ''
        except Exception as exc:
            ref = self.r.index.capture('administration.audit_after_confirmation', exc, chat_id)
            return 'the action was confirmed. local audit is unavailable.\nreference ' + ref

    async def dispatch(self, update, context):
        name = self.r.command_name(update)
        args = list(context.args or [])
        if not update.effective_user:
            raise ApplicationHandlerStop
        stateless = {'help','v','ivm','ginfo','admins','rights','source','pick','vote','riddle','callhealth','queue','nowplaying'}
        if not self.r.state_ready and name not in stateless:
            raise PublicError('local state is unavailable. check storage and the local runtime log before repeating this request')
        limit = 4 if name in ('help', 'note', 'rules') else 1
        if not self.r.rate((update.effective_chat.id, update.effective_user.id, name), limit, 8):
            raise PublicError('easy... wait a few secs and try again')
        fn = getattr(self, 'cmd_' + ('access' if name == 'modules' else name))
        await fn(update, args)
        raise ApplicationHandlerStop

    async def cmd_help(self, update, args):
        from ..ui.help import help_text
        user, chat = update.effective_user, update.effective_chat
        owner = user.id == self.r.owner
        available = registered(self.r.app)
        dm_owner = owner and chat.type == 'private'
        # One /help: a cached Telegraph page; the plain list only if Telegraph fails.
        try:
            pub = getattr(self.r.s, '_help_telegraph_v8', None)
            if pub is None:
                from ..help_telegraph_v6113 import HelpTelegraph
                pub = self.r.s._help_telegraph_v8 = HelpTelegraph(self.r.s)
            await pub.send_link(update.effective_message, chat.id, dm_owner, available)
            return
        except Exception as exc:
            self.r.index.capture('help.telegraph', exc, chat.id)
        admin = owner
        if not owner and chat.type in ('group', 'supergroup'):
            admin = is_admin(await self.r.bot.get_chat_member(chat.id, user.id, read_timeout=8))
        await self.r.say(update, help_text(admin=admin, owner=dm_owner, available=available))

    async def cmd_p(self, update, args):
        self.owner_dm(update)
        mg = getattr(self.r.s, 'multigroup', None)
        if not mg or not hasattr(mg, 'registry'):
            raise PublicError('the multigroup registry is not installed. preserve the existing source and install its multigroup module first')
        if not args or args[0] in ('list', 'lista'):
            rows = {int(cid): (str(lang), str(title)) for cid, (lang, title, *_) in mg.registry.records.items()}
            for cid in mg.baseline:
                rows.setdefault(int(cid), ('existing', 'original group'))
            text = '\n\n'.join(html.escape(f'{title}\n{cid}\n{lang}') for cid, (lang, title) in sorted(rows.items()))
            await self.r.say(update, card('authorized groups', text or 'no additional group is authorized',
                'p group_id to verify and authorize\np revoke group_id to revoke'))
            return
        if args[0] in ('revoke', 'revogar', 'remove'):
            if len(args) != 2 or not _GROUP.fullmatch(args[1]):
                raise PublicError('use p revoke group_id')
            cid = int(args[1])
            if cid in mg.baseline:
                raise PublicError('this is an original configured group. change its source configuration to revoke it')
            async with self.r.group_lock(cid):
                await mg.registry.revoke(cid, self.r.owner)
                await self.r.s.db.execute('UPDATE groups SET active=0,enabled=0,news_enabled=0,games_enabled=0 WHERE chat_id=?', (cid,))
                await self.r.s.db.execute('UPDATE content_settings SET enabled=0 WHERE chat_id=?', (cid,))
                await self.r.store.audit(cid, self.r.owner, 'group revoked')
            await self.r.say(update, card('group access revoked', str(cid), 'history and credentials were preserved'))
            return
        if len(args) not in (1, 2) or not _GROUP.fullmatch(args[0]):
            raise PublicError('use p group_id or p group_id language')
        cid = int(args[0])
        language = args[1].lower() if len(args) == 2 else mg.registry.records.get(cid, ('en', ''))[0]
        module = __import__(type(mg).__module__, fromlist=['LANGUAGES'])
        choices = getattr(module, 'LANGUAGES', {'pt': 'portuguese', 'en': 'english'})
        if language not in choices:
            raise PublicError('choose one of these languages: ' + ', '.join(choices))
        async with self.r.group_lock(cid):
            report = await probe(self.r, cid)
            await self.r.s.db.ensure_group(cid, report['title'], self.r.owner)
            await mg.registry.authorize(cid, language, report['title'], self.r.owner)
            if not mg.is_allowed(cid):
                raise RuntimeError('group registry did not confirm authorization')
            await self.r.store.audit(cid, self.r.owner, 'group authorized', detail=json.dumps({'language': language, 'commands': report['registered_commands']}))
        await self.r.say(update, summary(report))
        await self.r.publish_group(cid)

    async def cmd_access(self, update, args):
        chat = await self.admin(update)
        report = await probe(self.r, chat.id)
        if args and args[0] == 'all':
            rows = [r['command'] + ': ' + r['state'] for r in report['commands']]
            for i in range(0, len(rows), 70):
                await self.r.say(update, card('module access', html.escape('\n'.join(rows[i:i+70])),
                    'registered means installed. external services and live playback need their own request'))
        else:
            await self.r.say(update, summary(report))

    async def cmd_v(self, update, args):
        uid, rest = await self.target(update, args, self_default=True)
        if rest:
            raise PublicError('use v user_id, v @username or reply with v')
        chat = update.effective_chat
        if chat.type in ('group', 'supergroup'):
            self.group(update)
            await self.member(chat.id, uid)
        elif uid != update.effective_user.id and update.effective_user.id != self.r.owner:
            raise PublicError('use this request inside a group shared with that account')
        photos = await self.r.bot.get_user_profile_photos(uid, limit=1, read_timeout=8)
        if not photos.photos:
            raise PublicError('no profile photo is available to this bot')
        await self.r.bot.send_photo(chat.id, photos.photos[0][-1].file_id,
            message_thread_id=getattr(update.effective_message, 'message_thread_id', None))

    async def cmd_ivm(self, update, args):
        uid, rest = await self.target(update, args)
        if update.effective_chat.type == 'private':
            self.owner_dm(update)
            if not rest:
                cid = int(getattr(getattr(getattr(self.r.s, 'voice', None), 'cfg', None), 'chat_id', 0) or 0)
            elif len(rest) == 1 and _GROUP.fullmatch(rest[0]):
                cid = int(rest[0])
            else:
                raise PublicError('use ivm user_id authorized_group_id in the private owner chat')
            if not self.r.allowed(cid):
                raise PublicError('provide an authorized group identifier after the user identifier')
        else:
            cid = self.group(update).id
            if rest:
                raise PublicError('use ivm user_id or reply to a member with ivm')
        if self.r.ivm_busy >= 2:
            raise PublicError('two profile captures are running. try again shortly')
        self.r.ivm_busy += 1
        processing = None
        delivering = False
        try:
            processing = await update.effective_message.reply_text('processing capture', do_quote=True)
            async with asyncio.timeout(20):
                member = await self.member(cid, uid)
                user = member.user
                results = await asyncio.gather(
                    self.r.bot.get_user_profile_photos(uid, limit=1, read_timeout=7),
                    self.r.bot.get_chat(uid, read_timeout=7), return_exceptions=True)
            photos, public = results
            photo_text = str(photos.total_count) + ' accessible' if not isinstance(photos, BaseException) else 'unavailable'
            identity = html.escape(user.full_name)
            if user.username:
                identity += ' (@' + html.escape(user.username) + ')'
            fields = [identity + '; id ' + str(uid) + '.',
                      ('bot' if user.is_bot else 'user') + ' account; group role ' + str(member.status) + '; profile photos ' + photo_text + '.']
            if user.is_premium is True:
                fields.append('premium confirmed by telegram.')
            title = getattr(member, 'custom_title', None)
            if title:
                fields.append('administrator title ' + html.escape(short(title, 120)) + '.')
            bio = getattr(public, 'bio', None) if not isinstance(public, BaseException) else None
            if bio:
                fields.append('bio: ' + html.escape(short(bio, 500)))
            database = getattr(getattr(self.r.s, 'xp', None), 'db', None)
            if database and callable(getattr(database, 'privacy', None)) and callable(getattr(database, 'user', None)):
                try:
                    async with asyncio.timeout(3):
                        prefs = await database.privacy(uid)
                        self_query = uid == update.effective_user.id
                        if self_query or bool(prefs.get('publish_profile')):
                            observed = await database.user(cid, uid)
                            if observed:
                                fields.append('observed here: messages ' + str(int(observed.get('messages', 0))) +
                                    '; xp ' + str(int(observed.get('xp', 0))) + '; level ' + str(int(observed.get('level', 0))) + '.')
                                if self_query or bool(prefs.get('detailed')):
                                    fields.append('first observed ' + stamp(int(observed['first_at'])) +
                                        '; last observed ' + stamp(int(observed['last_at'])) + '.')
                except Exception as exc:
                    self.r.index.capture('ivm.optional_group_statistics', exc, cid)
            link = '<a href="tg://user?id=' + str(uid) + '">open profile</a>'
            report = card('account capture', *fields, link + '. membership verified in this group')
            delivering = True
            await processing.edit_text(report, parse_mode='HTML')
        except PublicError as exc:
            if processing:
                await processing.edit_text(str(exc))
            else:
                raise
        except Exception as exc:
            if delivering:
                raise
            ref = self.r.index.capture('ivm.capture', exc, cid)
            if processing:
                await processing.edit_text('capture unavailable\nreference ' + ref)
            else:
                raise
        finally:
            self.r.ivm_busy -= 1

    async def cmd_ginfo(self, update, args):
        chat = self.group(update)
        info, count = await asyncio.gather(self.r.bot.get_chat(chat.id, read_timeout=8),
                                          self.r.bot.get_chat_member_count(chat.id, read_timeout=8))
        fields = [html.escape(info.title or '') + '.',
                  str(count) + ' members; ' + str(info.type) + '; id ' + str(chat.id) + '.']
        if info.username:
            fields.append('@' + html.escape(info.username))
        if info.description:
            fields.append(html.escape(short(info.description, 700)))
        await self.r.say(update, card('group overview', *fields))

    async def cmd_admins(self, update, args):
        chat = self.group(update)
        members = await self.r.bot.get_chat_administrators(chat.id, read_timeout=8)
        fields = [html.escape(m.user.full_name) + ' (' + str(m.status) + (', ' + html.escape(m.custom_title) if getattr(m, 'custom_title', None) else '') + ')' for m in members]
        for i in range(0, len(fields), 15):
            await self.r.say(update, card('group administrators', ('; ' if len(fields) <= 3 else '\n').join(fields[i:i+15])))

    async def cmd_rights(self, update, args):
        chat = await self.admin(update)
        actor, bot = await asyncio.gather(self.r.bot.get_chat_member(chat.id, update.effective_user.id, read_timeout=8),
                                         self.r.bot.get_chat_member(chat.id, self.r.bot.id, read_timeout=8))
        fields = ('can_delete_messages','can_restrict_members','can_pin_messages','can_promote_members','can_manage_video_chats')
        def holders(key):
            names = [name for name, member in (('you',actor),('behanc',bot)) if has_right(member, key)]
            return ' and '.join(names) if names else 'unavailable'
        text = '\n'.join(k.removeprefix('can_').replace('_', ' ') + ': ' + holders(k) for k in fields)
        await self.r.say(update, card('administrator permissions', text))

    async def cmd_warn(self, update, args):
        await self.staff(update, 'warn')
        uid, rest = await self.target(update, args)
        chat = await self.staff(update, 'warn', uid)
        target = await self.member(chat.id, uid)
        reason = ' '.join(rest).strip() or 'group rules'
        if len(reason) > 400:
            raise PublicError('keep the reason within 400 characters')
        async with self.r.group_lock(chat.id):
            await self.r.store.execute('INSERT INTO warnings(chat_id,user_id,actor,reason,at) VALUES(?,?,?,?,?)',
                (chat.id, uid, update.effective_user.id, reason, int(time.time())))
            rows = await self.r.store.query('SELECT COUNT(*) AS total FROM warnings WHERE chat_id=? AND user_id=? AND active=1', (chat.id, uid))
            await self.r.store.audit(chat.id, update.effective_user.id, 'warning added', uid)
        from ..ui import text as T
        total = int(rows[0]['total'])
        await self.r.say(update, T.mod_action(target.user.full_name, 'warned', reason=reason,
            count_=T.count(total, 'active warning'), nxt='remove the latest one with /unwarn'))

    async def cmd_unwarn(self, update, args):
        await self.staff(update, 'warn')
        uid, rest = await self.target(update, args)
        chat = await self.staff(update, 'warn', uid)
        if rest:
            raise PublicError('Reply to the member with /unwarn, or send /unwarn and their ID')
        async with self.r.group_lock(chat.id):
            rows = await self.r.store.query('SELECT id FROM warnings WHERE chat_id=? AND user_id=? AND active=1 ORDER BY id DESC LIMIT 1', (chat.id, uid))
            if not rows:
                raise PublicError('this member has no active warning here')
            await self.r.store.execute('UPDATE warnings SET active=0 WHERE id=? AND chat_id=?', (rows[0]['id'], chat.id))
            await self.r.store.audit(chat.id, update.effective_user.id, 'warning removed', uid)
        from ..ui import text as T
        await self.r.say(update, T.blocks('the latest warning was removed', 'see what is left with /warnings'))

    async def cmd_warnings(self, update, args):
        chat = self.group(update)
        uid, rest = await self.target(update, args, self_default=True)
        if uid != update.effective_user.id:
            await self.staff(update, 'warn')
        if rest:
            raise PublicError('Reply to the member with /warnings, or send /warnings and their ID')
        rows = await self.r.store.query('SELECT reason,at FROM warnings WHERE chat_id=? AND user_id=? AND active=1 ORDER BY id DESC LIMIT 20', (chat.id, uid))
        from ..ui import text as T
        if not rows:
            return await self.r.say(update, T.Raw('there are no active warnings here'))
        who = 'You have' if uid == update.effective_user.id else 'This member has'
        await self.r.say(update, T.blocks(f'{who} {T.count(len(rows), "active warning")}' + (' (latest 20 shown)' if len(rows) == 20 else '.'),
            T.bullets('most recent first', [f'{stamp(r["at"])}, {r["reason"]}' for r in rows])))

    async def cmd_note(self, update, args):
        chat = self.group(update)
        if not args:
            rows = await self.r.store.query('SELECT name FROM notes WHERE chat_id=? AND name!=? ORDER BY name LIMIT 60', (chat.id, '_rules'))
            await self.r.say(update, card('group notes', '\n'.join(html.escape(r['name']) for r in rows) or 'no note has been saved',
                'note name to read\nnote set name text to save\nnote del name to remove'))
            return
        action = args[0].lower()
        if action in ('set', 'del'):
            await self.admin(update)
            if len(args) < (3 if action == 'set' else 2) or not _KEY.fullmatch(args[1].lower()) or args[1].lower() == '_rules':
                raise PublicError('use note set name text or note del name')
            name = args[1].lower()
            if action == 'set':
                body = ' '.join(args[2:])
                if len(body) > 2400:
                    raise PublicError('keep the note within 2400 characters')
                count = await self.r.store.query('SELECT COUNT(*) AS n FROM notes WHERE chat_id=?', (chat.id,))
                exists = await self.r.store.query('SELECT name FROM notes WHERE chat_id=? AND name=?', (chat.id, name))
                if count[0]['n'] >= 100 and not exists:
                    raise PublicError('this group has reached its 100 note limit')
                await self.r.store.execute('INSERT OR REPLACE INTO notes VALUES(?,?,?,?,?)', (chat.id, name, body, update.effective_user.id, int(time.time())))
            else:
                await self.r.store.execute('DELETE FROM notes WHERE chat_id=? AND name=?', (chat.id, name))
            await self.r.store.audit(chat.id, update.effective_user.id, 'note ' + action, detail=name)
            await self.r.say(update, card('note saved' if action == 'set' else 'note removed', html.escape(name)))
            return
        if len(args) != 1 or not _KEY.fullmatch(action):
            raise PublicError('use note name')
        rows = await self.r.store.query('SELECT body FROM notes WHERE chat_id=? AND name=?', (chat.id, action))
        if not rows:
            raise PublicError('this note does not exist in this group')
        await self.r.say(update, card(action, html.escape(rows[0]['body'])), preserve=True)

    async def cmd_rules(self, update, args):
        chat = self.group(update)
        if args:
            await self.admin(update)
            if args[0] != 'set' or len(args) < 2:
                raise PublicError('use rules to read or rules set text to update')
            text = ' '.join(args[1:])
            if len(text) > 2400:
                raise PublicError('keep the rules within 2400 characters')
            await self.r.store.execute('INSERT OR REPLACE INTO notes VALUES(?,?,?,?,?)',
                (chat.id, '_rules', text, update.effective_user.id, int(time.time())))
            await self.r.store.audit(chat.id, update.effective_user.id, 'rules updated')
            await self.r.say(update, card('group rules saved', 'use rules to read the current version'))
            return
        rows = await self.r.store.query('SELECT body FROM notes WHERE chat_id=? AND name=?', (chat.id, '_rules'))
        await self.r.say(update, card('group rules', html.escape(rows[0]['body']) if rows else 'no rules have been saved'), preserve=True)

    async def pin(self, update, args, *, remove=False):
        chat = await self.admin(update, 'can_pin_messages')
        reply = getattr(update.effective_message, 'reply_to_message', None)
        if not reply or args:
            raise PublicError('reply to the message with ' + ('unpin' if remove else 'pin'))
        method = self.r.bot.unpin_chat_message if remove else self.r.bot.pin_chat_message
        kw = {} if remove else {'disable_notification': True}
        result = await method(chat.id, message_id=reply.message_id, read_timeout=10, connect_timeout=5, pool_timeout=4, **kw)
        if result is not True:
            raise RuntimeError('telegram did not confirm pin action')
        detail = await self.confirmed_audit(chat.id, update.effective_user.id, 'message unpinned' if remove else 'message pinned', reply.message_id)
        await self.r.say(update, card('message unpinned' if remove else 'message pinned', 'telegram confirmed the change', detail))

    async def cmd_pin(self, update, args):
        await self.pin(update, args)

    async def cmd_unpin(self, update, args):
        await self.pin(update, args, remove=True)

    async def permissions(self, update, args, *, restore=False):
        chat = await self.admin(update, 'can_restrict_members')
        if chat.type != 'supergroup' or len(args) != 1 or args[0] not in _PERMISSIONS:
            raise PublicError('use ' + ('gunlock' if restore else 'glock') + ' media, links or polls in a supergroup')
        category = args[0]
        async with self.r.group_lock(chat.id):
            info = await self.r.bot.get_chat(chat.id, read_timeout=8)
            current = info.permissions.to_dict() if info.permissions else {}
            if not current:
                raise PublicError('telegram did not supply the current default permissions')
            saved = await self.r.store.query('SELECT snapshot FROM permissions WHERE chat_id=? AND category=?', (chat.id, category))
            if restore:
                if not saved:
                    raise PublicError('there is no saved restriction to restore for this category')
                previous = json.loads(saved[0]['snapshot'])
                if any(current.get(k) is not False for k in previous):
                    raise PublicError('these permissions changed after the lock. inspect rights before restoring them')
                changed = {**current, **previous}
            else:
                if saved:
                    raise PublicError('this category already has a saved restriction. use gunlock to restore it')
                previous = {k: current.get(k) for k in _PERMISSIONS[category]}
                if any(type(v) is not bool for v in previous.values()):
                    raise PublicError('telegram did not supply every permission needed for a reversible lock')
                changed = {**current, **dict.fromkeys(previous, False)}
                # Save BEFORE mutation so an ambiguous network response can be reconciled.
                await self.r.store.execute('INSERT INTO permissions VALUES(?,?,?)', (chat.id, category, json.dumps(previous)))
            try:
                result = await self.r.bot.set_chat_permissions(chat.id, ChatPermissions(**changed),
                    use_independent_chat_permissions=True, read_timeout=10, connect_timeout=5, pool_timeout=4)
            except Exception as exc:
                from telegram.error import BadRequest, Forbidden
                # These responses explicitly reject the operation. A network
                # timeout remains ambiguous and retains the recovery snapshot.
                if not restore and isinstance(exc, (BadRequest, Forbidden)):
                    await self.r.store.execute('DELETE FROM permissions WHERE chat_id=? AND category=?', (chat.id, category))
                raise
            if result is not True:
                raise RuntimeError('telegram did not confirm permissions')
            if restore:
                await self.r.store.execute('DELETE FROM permissions WHERE chat_id=? AND category=?', (chat.id, category))
            detail = await self.confirmed_audit(chat.id, update.effective_user.id, 'permissions restored' if restore else 'permissions restricted', detail=category)
        await self.r.say(update, card('permissions restored' if restore else 'permissions restricted', category,
            'telegram confirmed the change', detail))

    async def cmd_glock(self, update, args):
        await self.permissions(update, args)

    async def cmd_gunlock(self, update, args):
        await self.permissions(update, args, restore=True)

    async def cmd_audit(self, update, args):
        chat = await self.admin(update)
        rows = await self.r.store.query('SELECT action,actor,target,at FROM audit WHERE chat_id=? ORDER BY id DESC LIMIT 12', (chat.id,))
        text = '\n\n'.join(stamp(r['at']) + '\n' + html.escape(r['action']) + '\noperator ' + str(r['actor']) + ('\ntarget ' + str(r['target']) if r['target'] else '') for r in rows)
        await self.r.say(update, card('group administration', text or 'no action has been recorded by this module'))

    async def cmd_incidents(self, update, args):
        self.owner_dm(update)
        await self.r.index.flush()
        rows = await self.r.store.query('SELECT ref,area,kind,hits,last_at FROM incidents ORDER BY last_at DESC LIMIT 12')
        text = '\n\n'.join(html.escape(r['ref'] + '\n' + r['area'] + '\n' + r['kind']) + '\n' + str(r['hits']) + ' occurrences\n' + stamp(r['last_at']) for r in rows)
        await self.r.say(update, card('incident index', text or 'no indexed incident',
            f'queue {self.r.index.queue.qsize()}\ndropped {self.r.index.dropped}\npersistence failures {self.r.index.failed}',
            'use incident reference to inspect a local occurrence'))

    async def cmd_incident(self, update, args):
        self.owner_dm(update)
        if len(args) != 1 or not re.fullmatch('[a-f0-9]{12}', args[0]):
            raise PublicError('use incident reference')
        await self.r.index.flush()
        rows = await self.r.store.query('SELECT * FROM incidents WHERE ref=?', (args[0],))
        if not rows:
            raise PublicError('this incident reference is not in the local index')
        row = rows[0]
        # Escape and preserve diagnostics in an owner-only file; transport never dumps it inline.
        import io
        body = self.r.index.redact(json.dumps(row, ensure_ascii=False, indent=2))
        payload = io.BytesIO(body.encode('utf-8'))
        payload.name = 'behanc_incident_' + row['ref'] + '.txt'
        await self.r.bot.send_document(update.effective_chat.id, payload,
            caption='incident ' + row['ref'], protect_content=True)

    async def cmd_source(self, update, args):
        self.owner_dm(update)
        await self.r.say(update, card('behanc', 'source behanc\nunified interface ' + VERSION,
            str(len(registered(self.r.app))) + ' registered commands',
            'source identity and interface only. credentials and installed module history are preserved'))

    def voice_group(self, update):
        chat = self.group(update)
        voice = getattr(self.r.s, 'voice', None)
        configured = int(getattr(getattr(voice, 'cfg', None), 'chat_id', 0) or 0)
        if chat.id != configured:
            raise PublicError('this group has no configured native call session')
        return voice

    async def cmd_callhealth(self, update, args):
        voice = self.voice_group(update)
        if args:
            raise PublicError('use callhealth without arguments')
        driver = getattr(voice, 'driver', None)
        info = driver.diagnostics() if driver and callable(getattr(driver, 'diagnostics', None)) else {}
        info = info if isinstance(info, dict) else {}
        connected = getattr(voice, 'connected', None)
        connection = 'connected locally' if connected is True else 'not confirmed' if connected is None else 'disconnected locally'
        fields = [connection, 'engine ' + ('running' if info.get('alive') is True else 'not confirmed')]
        state = str(getattr(voice, 'state', 'unknown'))
        if state not in ('connected','disconnected','unknown'):
            fields.append('state ' + html.escape(state))
        retry = info.get('retry_in')
        if isinstance(retry, (int, float)) and retry > 0:
            fields.append('next recovery attempt in ' + str(round(retry)) + ' seconds')
        if info.get('last_reason'):
            ref = self.r.index.capture('voice.last_reason', str(info['last_reason']), update.effective_chat.id)
            fields.append('diagnostic reference ' + ref)
        await self.r.say(update, card('call overview', '; '.join(fields) + '.',
            "local engine status doesn't measure audio reception or remote video quality"))

    async def music_overview(self, update, args, *, queue=False):
        self.voice_group(update)
        if args:
            raise PublicError('just /queue or /nowplaying, nothing after')
        music = getattr(self.r.s, 'music', None)
        if music is None:
            raise PublicError('the music module is unavailable')
        from ..ui.text import queue_text, now_playing, blocks
        current = getattr(music, 'current', None)
        pending = list(getattr(music, 'queue', ()) or ())
        info = lambda t: (short(getattr(t, 'title', '') or 'untitled', 120), short(getattr(t, 'artist', '') or '', 80))
        if queue:
            total = sum(int(getattr(t, 'duration', 0) or 0) for t in pending)
            text = queue_text(info(current) if current else None, [info(t) for t in pending[:15]], total=total or None)
        elif current:
            title, artist = info(current)
            nxt = info(pending[0])[0] if pending else None
            text = now_playing(title, artist, length=getattr(current, 'duration', 0) or None, up_next=nxt)
            if str(getattr(music, 'state', '')).lower() == 'paused':
                text = blocks(text, 'paused rn')
        else:
            text = blocks('nothing playing rn', 'drop a song name or link w/ /play')
        await self.r.say(update, text)

    async def cmd_queue(self, update, args):
        await self.music_overview(update, args, queue=True)

    async def cmd_nowplaying(self, update, args):
        await self.music_overview(update, args)

    async def music_status_route(self, update, context):
        if list(context.args or []) != ['status']:
            return
        if not self.r.rate(('music_status', update.effective_chat.id, update.effective_user.id), 1, 8):
            raise PublicError('easy... wait a few secs and try again')
        await self.music_overview(update, [], queue=False)
        raise ApplicationHandlerStop

    async def cmd_pick(self, update, args):
        options = [s.strip() for s in ' '.join(args).split('|')]
        if not 2 <= len(options) <= 10 or any(not s or len(s) > 160 for s in options):
            raise PublicError('use pick first option | second option, with two to ten choices')
        await self.r.say(update, card('choice made', html.escape(secrets.choice(options))), preserve=True)

    async def cmd_vote(self, update, args):
        self.group(update)
        rows = [s.strip() for s in ' '.join(args).split('|')]
        if not 3 <= len(rows) <= 11 or not rows[0] or len(rows[0]) > 250 or any(not s or len(s) > 90 for s in rows[1:]):
            raise PublicError('use vote question | first option | second option, with two to ten choices')
        if len(set(s.lower() for s in rows[1:])) != len(rows)-1:
            raise PublicError('each poll option must be different')
        await self.r.bot.send_poll(update.effective_chat.id, rows[0], rows[1:], is_anonymous=True,
            message_thread_id=getattr(update.effective_message, 'message_thread_id', None))

    async def cmd_riddle(self, update, args):
        chat = self.group(update)
        if args:
            raise PublicError('use riddle without arguments')
        if len(self.last_riddle) > 512:
            self.last_riddle.clear()
        previous = self.last_riddle.get(chat.id)
        choice = secrets.choice([i for i in range(len(RIDDLES)) if i != previous])
        self.last_riddle[chat.id] = choice
        question, options, answer = RIDDLES[choice]
        order = list(range(len(options)))
        secrets.SystemRandom().shuffle(order)
        await self.r.bot.send_poll(chat.id, question, [options[i] for i in order], type='quiz',
            correct_option_ids=[order.index(answer)], is_anonymous=True, open_period=60,
            explanation='answer ' + options[answer],
            message_thread_id=getattr(update.effective_message, 'message_thread_id', None))
