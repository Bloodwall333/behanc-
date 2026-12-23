"""Every command gets an answer.

Many handlers end with a bare ``return`` for a cooldown, a private chat or a
member without rights: the person typed a command and nothing happened (the
image commands even flashed "Loading…" first). Each command update carries a
mark; every visible Bot API call made on its behalf sets it (rate limiter). If
all handlers of the update are done and nothing was shown, the reason is told
when it is known for certain. Otherwise only a SILENT COMMAND line is logged,
so a swallowed failure shows up in the log instead of nowhere.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import logging
import time

from telegram.error import BadRequest
from telegram.ext import Application

LOG = logging.getLogger('behanc.answers')
_mark: ContextVar = ContextVar('behanc_answer_mark', default=None)
_hidden: ContextVar = ContextVar('behanc_answer_hidden', default=False)
MAX_AGE = 120        # a command older than this came from the offline backlog
RECENT = {'ship': 31, 'integrity': 61}   # shared cooldowns longer than the usual 15 s
NOTICE_GAP = 8
NOTICES_PER_MINUTE = 4   # per group: they share the 18 messages a minute with the real answers

# One picture or prompt per group and cooldown: silence here means "just posted".
COOLDOWN = frozenset({'w', 'd', 'gc', 'messages', 'im', 'actv', 'msg', 'who', 'meow', 'ship', 'cw', 'qw', 'css',
                      'truth', 'dare', 'wyr', 'nhie', 'icebreaker', 'find', 'tap', 'countcheck', 'integrity',
                      'log', 'quiz', 'quizeasy', 'quizmed', 'quizmedium', 'quizhard'})
# Cards drawn inside their own handler: silence without a cooldown is a failure.
CARDS = frozenset({'w', 'd', 'gc', 'messages', 'im', 'actv', 'msg', 'cw', 'qw', 'css', 'ship', 'who', 'meow'})
# Owner tools that ignore strangers on purpose; /help never shows them to anyone else.
PRIVATE_TOOLS = frozenset({'clear', 'log', 'logs', 'errors', 'erros', 'beconfig', 'p', 'z'})


class Mark:
    __slots__ = ('shown', 'tasks')

    def __init__(self):
        self.shown = False
        self.tasks = []


def visible_call(name: str) -> bool:
    return name.startswith(('send', 'edit', 'copy', 'forward', 'delete', 'answer', 'restrict', 'ban', 'unban',
                            'promote', 'pin', 'unpin', 'setmessagereaction', 'setchat')) and name != 'sendchataction'


def note(endpoint: str, exc: BaseException | None = None) -> None:
    """Called by the rate limiter after each request. Only a definite rejection leaves the mark open."""
    mark = _mark.get()
    if mark is None or mark.shown or _hidden.get() or isinstance(exc, BadRequest):
        return
    if visible_call(endpoint.lower().replace('_', '')):
        mark.shown = True


def hide() -> None:
    """The current task's calls (the Loading… placeholder) do not count as an answer."""
    _hidden.set(True)


class AnsweringApplication(Application):
    """PTB Application that notices command updates nobody answered."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.answers = None

    def create_task(self, coroutine, update=None, *, name=None):
        task = super().create_task(coroutine, update=update, name=name)
        mark = _mark.get()
        if mark is not None and update is not None:
            mark.tasks.append(task)
        return task

    async def process_update(self, update):
        guard = self.answers
        command = guard.command(update) if guard is not None else None
        if command is None:
            return await super().process_update(update)
        mark = Mark()
        token = _mark.set(mark)
        try:
            await super().process_update(update)
        finally:
            _mark.reset(token)
        if not mark.shown:
            guard.follow(update, command, mark)
        guard.remember(update, command)


class Answers:
    def __init__(self, app, service):
        self.app, self.service = app, service
        self.recent: dict[tuple, float] = {}
        self.told: dict[tuple, float] = {}
        self.tasks: set[asyncio.Task] = set()

    def known(self):
        from .behanc_v62862.capabilities import registered
        return registered(self.app)

    def command(self, update):
        msg = getattr(update, 'message', None)
        text = getattr(msg, 'text', None)
        user = getattr(update, 'effective_user', None)
        if not text or text[0] not in '/.' or user is None or user.is_bot:
            return None
        name, _, at = text.split(None, 1)[0][1:].partition('@')
        name = name.lower()
        if text[0] == '.' and '.' + name not in self.known():
            return None
        if at and at.lower() != str(self.app.bot.username).lower():
            return None
        if text[0] == '/' and name not in self.known():
            return None
        if msg.date and time.time() - msg.date.timestamp() > MAX_AGE:
            return None
        return name

    @staticmethod
    def _trim(table, limit):
        while len(table) > limit:
            table.pop(next(iter(table)))

    def remember(self, update, name):
        key = (update.effective_chat.id, name)
        self.recent.pop(key, None)
        self.recent[key] = time.monotonic()
        self._trim(self.recent, 512)

    def follow(self, update, name, mark):
        last = self.recent.get((update.effective_chat.id, name))
        task = asyncio.create_task(self._settle(update, name, mark, last), name='behanc_unanswered')
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _settle(self, update, name, mark, last):
        if mark.tasks:
            await asyncio.wait(mark.tasks, timeout=300)
        await asyncio.sleep(.5)   # a queued job may answer right after its handler returned
        if mark.shown:
            return
        try:
            text = await self.reason(update, name, last)
        except Exception as exc:
            LOG.info('reason for /%s unavailable: %s', name, type(exc).__name__)
            text = None
        chat, user = update.effective_chat, update.effective_user
        if text is None:
            return
        now, key = time.monotonic(), (chat.id, user.id, name)
        if now - self.told.get(key, -1e9) < NOTICE_GAP:
            return
        if sum(now - at < 60 for (where, *_), at in self.told.items() if where == chat.id) >= NOTICES_PER_MINUTE:
            return
        self.told.pop(key, None)
        self.told[key] = now
        self._trim(self.told, 512)
        try:
            await update.effective_message.reply_text(text, allow_sending_without_reply=True)
        except Exception as exc:
            LOG.info('notice for /%s not sent: %s', name, type(exc).__name__)

    async def reason(self, update, name, last):
        from .behanc_v62862.capabilities import ADMIN, is_admin
        from .handlers import OWNER_ID
        from .moderation_rights import SELF_CHECKED
        from .ui.commands import COMMANDS
        chat, user = update.effective_chat, update.effective_user
        if name in SELF_CHECKED:   # refused seconds ago with the real reason; a /g right needs no admin
            return None
        owner = user.id == OWNER_ID
        row = next((c for c in COMMANDS if c.name == name), None)
        if not owner and (name in PRIVATE_TOOLS or (row and row.category == 'Owner')):
            return None
        if chat.type == 'private':
            return f'/{name} only works in a group'
        runtime = getattr(self.service, 'multigroup', None)
        if runtime is not None and not runtime.is_allowed(chat.id):
            return None
        restricted = (row and row.admin) or name in ADMIN or name == 'staff'
        if name == 'beconfig':
            return '/beconfig only works in our private chat'
        if restricted and not owner and not is_admin(await self.app.bot.get_chat_member(chat.id, user.id)):
            return f'/{name} is for admins only'
        if name in COOLDOWN and last is not None and time.monotonic() - last < RECENT.get(name, 15):
            return f'easy... /{name} was just used here, wait a few secs'
        LOG.warning('SILENT COMMAND | /%s ended without an answer', name)
        return f"couldn't make /{name} this time, try again in a bit" if name in CARDS else None


def install(app, service):
    app.answers = service.answers = Answers(app, service)
    return app.answers
