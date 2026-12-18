"""Final, per-bot integration layer. Keeps existing transports and permission gates."""
from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from collections.abc import Set
import functools
import html
import inspect
import logging
import os
import re
import time

from telegram import BotCommand, BotCommandScopeChat, BotCommandScopeChatAdministrators, Update
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          MessageHandler, TypeHandler, filters)

from .capabilities import ADMIN, OWNER, VOICE, registered
from .commands import Commands, DESCRIPTIONS, NAMES, PublicError
from .incidents import CaptureHandler, Incidents
from .presentation import card, clean, command_context, format_request, preserve_content, short, split_html
from .store import Store
from . import reporting

LOG = logging.getLogger('behanc.runtime62')
MARKER = 'BEHANC_UNIFIED_62862'
GUARD_GROUP = -1_000_000
# Commands whose handlers run before GUARD_GROUP. The early gate sits ahead of
# all of them so an unauthorized group can never reach them.
EARLY_GATE_GROUP = -10_000_300
EARLY_COMMANDS = frozenset({'errors', 'erros', 'w', 'ney', 'delc', 'afk', 'find', 'tap',
                            'reps', 'rep', 'repstatus', 'profile'})
BARE_GROUP = -999_999
COMMAND_GROUP = -999_900
_EXTERNAL_COMMANDS = frozenset({'trs', 'translate', 'ocr', 'transcribe', 'transcription', 'note', 'rules'})
_GROUP_SENDS = frozenset({'sendMessage','sendPhoto','sendVideo','sendAnimation','sendAudio','sendVoice',
    'sendDocument','sendPoll','sendMediaGroup','sendSticker','sendVideoNote','sendDice','sendGame','copyMessage','forwardMessage'})


class AuthorizedGroups(Set):
    """A live view for reviewed Bot API-only modules, including later revocations."""
    def __init__(self, runtime):
        self.runtime = runtime
    def __contains__(self, value):
        return self.runtime.allowed(value)
    def __iter__(self):
        mg = getattr(self.runtime.s, 'multigroup', None)
        if mg:
            return iter(set(mg.baseline) | set(mg.registry.records))
        primary = int(getattr(getattr(getattr(self.runtime.s, 'voice', None), 'cfg', None), 'chat_id', 0) or 0)
        return iter({primary} if primary < 0 else set())
    def __len__(self):
        return sum(1 for _ in self)


class Runtime:
    def __init__(self, app, service):
        self.app, self.s, self.bot = app, service, service.bot
        from ..handlers import OWNER_ID
        self.owner = int(OWNER_ID)
        self.store = Store(service.config.data_dir)
        self.index = Incidents(self.store)
        self.commands = Commands(self)
        self.state_ready = False
        self.started = False
        self.closed = False
        self.ivm_busy = 0
        self._rates = {}
        self._locks = {}
        self._wrapped = []
        self._latencies = defaultdict(lambda: deque(maxlen=64))
        self._notified = {}
        self._transport = None
        self._legacy_record = None
        self._publisher = None
        self._old_loop_error = None
        self._loop_error = None
        self._scope_overrides = []
        self._log_handler = CaptureHandler(self.index)

    def allowed(self, chat_id):
        try:
            cid = int(chat_id)
        except (ValueError, TypeError):
            return False
        mg = getattr(self.s, 'multigroup', None)
        if mg and callable(getattr(mg, 'is_allowed', None)):
            return bool(mg.is_allowed(cid))
        # Supports read-only use on the old complete snapshot; new authorization
        # still requires the real multigroup registry and is never fabricated.
        primary = int(getattr(getattr(getattr(self.s, 'voice', None), 'cfg', None), 'chat_id', 0) or 0)
        return cid < 0 and cid == primary

    def group_lock(self, cid):
        return self._locks.setdefault(int(cid), asyncio.Lock())

    def rate(self, key, limit, window):
        now = time.monotonic()
        if len(self._rates) > 4096:
            self._rates = {k: q for k, q in self._rates.items() if q and now-q[-1] < 60}
        q = self._rates.setdefault(key, deque())
        while q and q[0] <= now-window:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True

    def command_name(self, update):
        text = getattr(getattr(update, 'effective_message', None), 'text', '') or ''
        return text.split(None, 1)[0].lstrip('/').split('@', 1)[0].lower() if text else ''

    def hidden(self, name):
        return name in OWNER or bool(re.search(r'(?:cover$|^mtproto|^debug|^diagnos|^repair|^integrity|^countcheck|^sync)', name))

    def description(self, name):
        for module_name in ('COMMON', 'ADMIN', 'OWNER_ONLY'):
            try:
                from .. import handlers
                rows = getattr(handlers, module_name, ())
                for row in rows:
                    if isinstance(row, (tuple, list)) and len(row) == 2 and row[0] == name:
                        return clean(str(row[1]), registered(self.app))
            except (ImportError, TypeError):
                pass
        return 'open ' + name

    async def say(self, update, text, *, preserve=False):
        token = preserve_content.set(preserve)
        try:
            # Text is already escaped by each command; avoid cutting an HTML tag.
            result = None
            for part in split_html(text):
                result = await update.effective_message.reply_text(part, parse_mode='HTML', do_quote=False)
            return result
        finally:
            preserve_content.reset(token)

    async def early_gate(self, update, context):
        chat = update.effective_chat
        msg = update.effective_message
        if not chat or chat.type not in ('group', 'supergroup') or not msg or not msg.text:
            return
        name = msg.text.split(None, 1)[0].lstrip('/.').split('@', 1)[0].lower()
        if name in EARLY_COMMANDS and not self.allowed(chat.id):
            raise ApplicationHandlerStop

    async def guard(self, update, context):
        chat = update.effective_chat
        if not chat or chat.type not in ('group', 'supergroup'):
            return
        if not self.allowed(chat.id):
            if update.callback_query:
                await update.callback_query.answer('this group is not authorized', show_alert=True)
            raise ApplicationHandlerStop
        name = self.command_name(update)
        primary = int(getattr(getattr(getattr(self.s, 'voice', None), 'cfg', None), 'chat_id', 0) or 0)
        if name in VOICE and chat.id != primary:
            if self.rate(('voice_scope', chat.id), 1, 15):
                await self.say(update, card('call unavailable', 'this group has no configured native call session. other authorized modules remain available.'))
            raise ApplicationHandlerStop

    async def bare(self, update, context):
        msg = update.effective_message
        if not msg or update.edited_message or not update.message or not msg.text or '\n' in msg.text:
            return
        if os.getenv('BEHANC_PLAIN_COMMANDS', '0').strip().lower() in ('0','false','off'):
            return
        first, *tail = msg.text.split(None, 1)
        inventory = registered(self.app)
        if first not in inventory or not re.fullmatch('[a-z0-9_]{1,32}', first):
            return
        if getattr(msg, 'via_bot', None) or getattr(msg, 'forward_origin', None):
            return
        user = update.effective_user
        if not user or user.is_bot or not self.rate(('bare', msg.chat_id, user.id), 3, 5):
            raise ApplicationHandlerStop
        # Build a fresh Update through the public de_json API. Never mutate frozen
        # Telegram objects, offsets, reply targets or the original stored message.
        data = update.to_dict()
        body = data['message']
        body['text'] = '/' + first + (' ' + tail[0] if tail else '')
        original_entities = body.get('entities') or []
        body['entities'] = [{'type':'bot_command','offset':0,'length':len(first)+1}]
        # Original entity offsets shift by exactly one ASCII character.
        body['entities'].extend({**e, 'offset': e['offset']+1} for e in original_entities if e.get('type') != 'bot_command')
        clone = Update.de_json(data, self.bot)
        await self.app.process_update(clone)
        raise ApplicationHandlerStop

    async def old_auth(self, update, context):
        await update.callback_query.answer('use p group_id in the private owner chat to run the current access check', show_alert=True)
        raise ApplicationHandlerStop

    async def help_callback(self, update, context):
        await update.callback_query.answer()
        value = str(update.callback_query.data)
        match = re.search(r':(\d+)$', value)
        # Legacy help pagination was zero-based.
        await self.commands.cmd_help(update, [str(int(match[1])+1)] if match else [])
        raise ApplicationHandlerStop

    async def notify_error(self, update, exc, area):
        chat = getattr(update, 'effective_chat', None)
        ref = None if isinstance(exc, PublicError) else self.index.capture(area, exc, getattr(chat, 'id', None))
        message = getattr(update, 'effective_message', None)
        callback = getattr(update, 'callback_query', None)
        if isinstance(exc, PublicError):
            text = str(exc)
        elif isinstance(exc, PermissionError) or isinstance(exc, Forbidden):
            text = 'this request needs additional permission.\nreference ' + ref
        elif isinstance(exc, RetryAfter):
            text = 'telegram is limiting requests. please wait before trying again.\nreference ' + ref
        elif isinstance(exc, (TimedOut, NetworkError, TimeoutError)):
            text = 'confirmation is unavailable. check the current state before repeating this request.\nreference ' + ref
        else:
            text = 'this request could not be completed.\nreference ' + ref
        ident = (getattr(chat, 'id', None), getattr(update, 'update_id', None), area)
        if ident in self._notified:
            return
        self._notified[ident] = time.monotonic()
        if len(self._notified) > 1024:
            now = time.monotonic()
            self._notified = {k:v for k,v in self._notified.items() if now-v < 60}
        try:
            if callback:
                await callback.answer(short(text, 180), show_alert=True)
            elif message and (self.command_name(update) in registered(self.app)):
                await message.reply_text(text, do_quote=False)
        except (Exception,):
            # A failed notification is indexed but never retried; Telegram may
            # already have accepted a request whose acknowledgement was lost.
            self.index.capture('error_notification', 'notification unavailable', getattr(chat, 'id', None))

    def wrap_handler(self, handler):
        original = handler.callback
        if getattr(original, '_behanc62', False):
            return
        names = set(getattr(handler, 'commands', ()))
        qualified = getattr(original, '__qualname__', '')
        external_callback = not names and bool(re.search('transcrib|transcri', qualified, re.I))

        @functools.wraps(original)
        async def protected(update, context):
            name = self.command_name(update)
            token = command_context.set(name)
            keep = preserve_content.set(name in _EXTERNAL_COMMANDS or external_callback)
            began = time.perf_counter()
            try:
                # No deadlines around legacy voice RPCs: canceling those RPCs
                # can kill their native worker. Their own timeouts remain intact.
                return await original(update, context)
            except asyncio.CancelledError:
                raise
            except ApplicationHandlerStop:
                raise
            except PublicError as exc:
                await self.notify_error(update, exc, 'validation.' + (name or qualified))
                raise ApplicationHandlerStop
            except Exception as exc:
                await self.notify_error(update, exc, 'handler.' + (name or qualified))
                raise ApplicationHandlerStop
            finally:
                if names:
                    self._latencies[name or qualified].append(time.perf_counter()-began)
                preserve_content.reset(keep)
                command_context.reset(token)
        protected._behanc62 = True
        handler.callback = protected
        self._wrapped.append((handler, original, protected))

    def install_transport(self):
        cls = type(self.bot)
        original = cls._do_post
        required = {'endpoint','data'}
        if not required.issubset(inspect.signature(original).parameters):
            raise RuntimeError('unsupported telegram transport interface')

        @functools.wraps(original)
        async def post(bot, endpoint, data, *args, **kwargs):
            if bot is not self.bot:
                return await original(bot, endpoint, data, *args, **kwargs)
            # Reads, polling, identifiers, credentials, files and audio streams
            # take the existing route; only visible request fields are restyled.
            revised = format_request(endpoint, data, registered(self.app), self.index.capture)
            for key in ('text','caption','question','explanation'):
                value = revised.get(key)
                if isinstance(value, str) and self.index.sensitive(value):
                    ref = self.index.capture('outgoing_secret', value, revised.get('chat_id'))
                    revised[key] = 'This output is unavailable.\nreference ' + ref
                    revised.pop('entities' if key == 'text' else 'caption_entities', None)
                    revised['parse_mode'] = None
            cid = revised.get('chat_id')
            numeric_cid = int(cid) if isinstance(cid, (int, str)) and re.fullmatch(r'-?\d+', str(cid)) else 0
            if endpoint in _GROUP_SENDS and numeric_cid < 0 and not self.allowed(numeric_cid):
                raise PermissionError('group is not authorized for behanc output')
            try:
                return await original(bot, endpoint, revised, *args, **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.index.capture('api.' + endpoint, exc, cid)
                raise
        setattr(cls, '_do_post', post)
        self._transport = (cls, original, post)

    def compatibility(self):
        automation = getattr(self.s, 'automation', None)
        method = getattr(automation, 'publish', None)
        if not method:
            return
        params = inspect.signature(method).parameters
        if 'prefer_visual' in params or any(p.kind == p.VAR_KEYWORD for p in params.values()):
            return
        @functools.wraps(method)
        async def publish(*args, **kwargs):
            # Known API mismatch from the archived quiz call sites. Nothing else
            # is stripped; unrelated TypeErrors still enter the incident index.
            kwargs.pop('prefer_visual', None)
            return await method(*args, **kwargs)
        automation.publish = publish
        self._publisher = (automation, method, publish)

    def reviewed_admission(self):
        seen = set()
        for handlers in self.app.handlers.values():
            for handler in handlers:
                callback = handler.callback
                visited = set()
                while callback and id(callback) not in visited:
                    visited.add(id(callback))
                    obj = getattr(callback, '__self__', None)
                    if obj and id(obj) not in seen and type(obj).__name__ == 'AutoTranscriber' and type(obj).__module__.split('.')[-1] == 'auto_transcribe_v62859':
                        seen.add(id(obj))
                        original = getattr(obj, 'allowed', None)
                        if isinstance(original, (set, frozenset, tuple, list)):
                            view = AuthorizedGroups(self)
                            obj.allowed = view
                            self._scope_overrides.append((obj, original, view))
                    callback = getattr(callback, '__wrapped__', None)

    def menu_names(self, admin=False):
        names = registered(self.app)
        return sorted(n for n in names if not self.hidden(n) and (admin or n not in ADMIN))[:100]

    async def publish_group(self, cid):
        for scope, admin in ((BotCommandScopeChat(cid), False), (BotCommandScopeChatAdministrators(cid), True)):
            try:
                await self.bot.set_my_commands([BotCommand(n, DESCRIPTIONS.get(n, self.description(n))) for n in self.menu_names(admin)], scope=scope)
            except Exception as exc:
                self.index.capture('menu.group', exc, cid)

    async def start(self):
        if self.started:
            return
        self.started = True
        try:
            await self.store.open()
            self.state_ready = True
            await self.index.start()
        except Exception as exc:
            self.index.capture('state_startup', exc)
            LOG.error('behanc optional state unavailable: %s', type(exc).__name__)
        try:
            # setMyName has a tiny quota: calling it on every boot earned a
            # 6-hour 429. Only rename when the name is actually different.
            current = await self.bot.get_my_name(read_timeout=8)
            if getattr(current, 'name', None) != 'Behanc':
                await self.bot.set_my_name('Behanc', read_timeout=8)
        except Exception as exc:
            if type(exc).__name__ != 'RetryAfter':
                self.index.capture('source_name', exc)
        # The existing publisher already owns all scopes. Augment its allowlists
        # before it runs, rather than creating another competing menu loop.
        LOG.info('behanc ready | registered_commands=%d state=%s', len(registered(self.app)), self.state_ready)
        await self.maintenance63.start()
        await self.upgrade64.start()

    async def close(self):
        if self.closed:
            return
        self.closed = True
        await self.upgrade64.close()
        await self.maintenance63.close()
        reporting.unbind(self.index)
        logging.getLogger().removeHandler(self._log_handler)
        loop = asyncio.get_running_loop()
        if loop.get_exception_handler() is self._loop_error:
            loop.set_exception_handler(self._old_loop_error)
        if self.state_ready:
            await self.index.close()
        else:
            self.index.closed = True
        if self._transport:
            cls, original, wrapped = self._transport
            if cls._do_post is wrapped:
                setattr(cls, '_do_post', original)
        if self._legacy_record:
            obj, original, wrapped = self._legacy_record
            if obj.record is wrapped:
                obj.record = original
        if self._publisher:
            obj, original, wrapped = self._publisher
            if obj.publish is wrapped:
                obj.publish = original
        for handler, original, wrapped in self._wrapped:
            if handler.callback is wrapped:
                handler.callback = original
        for obj, original, view in self._scope_overrides:
            if obj.allowed is view:
                obj.allowed = original


def _extend_existing_menu():
    try:
        from ..final_core_v62775 import menus
    except ImportError:
        return
    public = ('ivm','ginfo','admins','note','rules','pick','vote','riddle')
    admin = ('rights','access','modules','warn','unwarn','warnings','pin','unpin','glock','gunlock','audit')
    menus.MEMBER = tuple(dict.fromkeys((*menus.MEMBER, *public)))
    menus.ADMIN = tuple(dict.fromkeys((*menus.ADMIN, *admin)))
    menus.SENSITIVE = frozenset(menus.SENSITIVE) | frozenset(admin)
    for name, desc in DESCRIPTIONS.items():
        menus.DESCRIPTIONS[name] = (desc, desc)


def install(app, service):
    if getattr(service, 'behanc62', None):
        return service.behanc62
    runtime = Runtime(app, service)
    service.behanc62 = runtime
    reporting.bind(runtime.index)
    runtime.compatibility()
    from ..behanc_v62863.runtime import install as install_maintenance63
    install_maintenance63(runtime)
    runtime.reviewed_admission()
    runtime.install_transport()
    # BEHANC_MUSIC_REP_62864_1
    from ..behanc_v62864.runtime import install as install_upgrade64
    install_upgrade64(runtime)
    logging.getLogger().addHandler(runtime._log_handler)
    legacy = getattr(service, 'errors', None)
    if legacy and callable(getattr(legacy, 'record', None)):
        original = legacy.record
        @functools.wraps(original)
        async def record(category, error, chat_id=None):
            runtime.index.capture('legacy.' + str(category), error, chat_id)
            return await original(category, error, chat_id)
        legacy.record = record
        runtime._legacy_record = (legacy, original, record)
    loop = asyncio.get_running_loop()
    runtime._old_loop_error = loop.get_exception_handler()
    def loop_error(loop, context):
        runtime.index.capture('asyncio', context.get('exception') or context.get('message') or 'background task error')
        if runtime._old_loop_error:
            runtime._old_loop_error(loop, context)
    runtime._loop_error = loop_error
    loop.set_exception_handler(loop_error)
    app.add_handler(TypeHandler(Update, runtime.guard), group=GUARD_GROUP)
    app.add_handler(TypeHandler(Update, runtime.early_gate), group=EARLY_GATE_GROUP)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, runtime.bare), group=BARE_GROUP)
    app.add_handler(CommandHandler(NAMES, runtime.commands.dispatch), group=COMMAND_GROUP)
    app.add_handler(CallbackQueryHandler(runtime.old_auth, pattern=r'^mgp:'), group=COMMAND_GROUP)
    app.add_handler(CallbackQueryHandler(runtime.help_callback, pattern=r'^(?:home:help|mghelp:\d+|bc75:h:\d+)$'), group=COMMAND_GROUP)
    app.add_handler(CommandHandler('music', runtime.commands.music_status_route), group=COMMAND_GROUP)
    for group in app.handlers.values():
        for handler in group:
            runtime.wrap_handler(handler)
    async def errors(update, context):
        runtime.index.capture('application', context.error, getattr(getattr(update, 'effective_chat', None), 'id', None))
    app.add_error_handler(errors)
    _extend_existing_menu()
    # BEHANC_WHISPER_PRIVATE_62887
    from ..behanc_whisper_v62887 import install as _whisper_install_62887
    _whisper_install_62887(app, service)
    from ..behanc_str_v62901 import install as install_str29
    install_str29(runtime)
    return runtime
