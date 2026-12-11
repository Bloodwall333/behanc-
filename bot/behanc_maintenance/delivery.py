"""BEHANC: deterministic deleted-command reply recovery.

Only explicit BadRequest reply-not-found may trigger another send. Never retry
unknown network failures or other BadRequest responses: Telegram might have
already accepted the media. The tracker retains message identifiers only.
"""
from __future__ import annotations

from collections import OrderedDict
from html import escape
import logging
import re
import time

from telegram import ReplyParameters
from telegram.error import BadRequest
from telegram.ext import MessageHandler, filters, ApplicationHandlerStop

LOG = logging.getLogger('behanc.delivery')
ALIASES = re.compile(r'^\s*(profile|gen|tts|errors|erros)(?:@[A-Za-z0-9_]{5,32})?(?:\s+[^\n]*)?\s*$', re.I)
ALIAS_FILTER = re.compile(r'^\s*(?:(?:profile|errors|erros)(?:@[A-Za-z0-9_]{5,32})?(?:\s+@[A-Za-z0-9_]{5,32})?\s*|tts(?:@[A-Za-z0-9_]{5,32})?(?:\s+[^\n]{1,100})?\s*|gen(?:@[A-Za-z0-9_]{5,32})?\s+\S.{0,4000})$', re.I)
COMMANDISH = re.compile(r'^\s*(?:/|(?:profile|gen|tts|errors|erros)(?:@[A-Za-z0-9_]{5,32})?(?:\s|$))', re.I)
MAX_RECENT = 4096
TTL = 1200


def user_privacy_restricted(exc: Exception) -> bool:
    if not isinstance(exc, BadRequest):
        return False
    message = str(exc).lower().replace(' ', '_').replace('-', '_')
    return 'button_user_privacy_restricted' in message or 'user_privacy_restricted' in message


def reply_was_deleted(exc: Exception) -> bool:
    if not isinstance(exc, BadRequest):
        return False
    text = str(exc).lower()
    return any(word in text for word in (
        'message to be replied not found',
        'replied message not found',
        'reply message not found',
        'message to reply not found',
    ))


class DeliveryTracker:
    """Tracks last visible ordinary message within the same chat/topic/user.

    Telegram privacy mode and offline periods may mean no such message exists.
    A tracker cannot retrieve chat history or prove a message still exists.
    """
    def __init__(self):
        self.items = OrderedDict()
        self.registered = False

    def remember(self, message, user):
        if not user or getattr(user, 'is_bot', False):
            return
        chat_id = getattr(message, 'chat_id', None)
        mid = getattr(message, 'message_id', None)
        if not isinstance(chat_id, int) or not isinstance(mid, int):
            return
        content = getattr(message, 'text', None) or getattr(message, 'caption', None)
        if not content and not any(getattr(message, k, None) for k in ('photo','video','audio','voice','document','sticker','animation')):
            return
        if isinstance(content, str) and COMMANDISH.match(content):
            return
        if getattr(message, 'sender_chat', None) is not None:
            return
        key = (chat_id, user.id, getattr(message, 'message_thread_id', None))
        now = time.monotonic()
        self.items.pop(key, None)
        self.items[key] = (mid, now)
        self._trim(now)

    def _trim(self, now):
        while self.items:
            oldest = next(iter(self.items.values()))[1]
            if len(self.items) <= MAX_RECENT and now - oldest <= TTL:
                break
            self.items.popitem(last=False)

    def latest(self, chat_id, user_id, thread_id, *, exclude=()):
        if not isinstance(user_id, int):
            return None
        key = (chat_id, user_id, thread_id)
        record = self.items.get(key)
        if record is None:
            return None
        mid, when = record
        if time.monotonic() - when > TTL or mid in exclude:
            self.items.pop(key, None)
            return None
        return mid

    def invalidate(self, chat_id, user_id, thread_id, message_id):
        key = (chat_id, user_id, thread_id)
        existing = self.items.get(key)
        if existing and existing[0] == message_id:
            self.items.pop(key, None)

    async def record(self, update, context):
        msg, user = getattr(update, 'message', None), update.effective_user
        if msg is not None and user is not None:
            self.remember(msg, user)


async def send_with_recovery(bot, method: str, *, chat_id: int,
                             request_message_id: int | None,
                             requester_id: int | None,
                             requester_name: str = '',
                             requester_username: str | None = None,
                             thread_id: int | None = None,
                             tracker: DeliveryTracker | None = None,
                             **fields):
    """Try original reply, then last known user message, then @mention.

    Only retry on a definite reply-target rejection. File streams are rewound
    before the alternate attempt. A retry does not repeat provider work.
    Other Telegram errors propagate unchanged, avoiding duplicate output.
    """
    send = getattr(bot, method)
    if not callable(send):
        raise ValueError('invalid telegram send method')
    kwargs = dict(fields)
    kwargs['chat_id'] = chat_id
    if thread_id is not None:
        kwargs['message_thread_id'] = thread_id

    attempts = []
    alternative = tracker.latest(chat_id, requester_id, thread_id, exclude=(request_message_id,)) if tracker else None
    # Photos and documents prefer the last known ordinary requester message;
    # a stale/deleted reply falls back to command, then a clean standalone send.
    if method in ('send_photo', 'send_document'):
        if alternative is not None:
            attempts.append(('last_message', alternative))
        elif isinstance(request_message_id, int):
            attempts.append(('command_reply', request_message_id))
        attempts.append(('plain_fallback', None))
    else:
        if isinstance(request_message_id, int):
            attempts.append(('command_reply', request_message_id))
        if alternative is not None:
            attempts.append(('last_message', alternative))
        attempts.append(('mention_fallback', None))

    for phase, reply_id in attempts:
        tagged = False
        params = dict(kwargs)
        params.pop('reply_parameters', None)
        if reply_id is not None:
            params['reply_parameters'] = ReplyParameters(
                message_id=reply_id, allow_sending_without_reply=False,
            )
        elif requester_id is not None and phase != 'plain_fallback':
            # Telegram will tag the invoking user only after both reply routes
            # are rejected. No arbitrary user history is fetched.
            label = escape((requester_name or requester_username or 'Usuário')[:70])
            tag = f'<a href="tg://user?id={int(requester_id)}">{label}</a>'
            if method == 'send_message':
                original = params.get('text', '')
                if 'parse_mode' not in params and 'entities' not in params:
                    params['text'] = tag + '\n' + escape(str(original))
                    params['parse_mode'] = 'HTML'
                    tagged = True
                elif params.get('parse_mode') == 'HTML':
                    params['text'] = tag + '\n' + str(original)
                    tagged = True
            elif method in ('send_photo', 'send_document', 'send_voice'):
                # These modules have no caption. Do not corrupt an existing
                # Markdown caption by appending HTML into a different format.
                if not params.get('caption') and 'caption_entities' not in params:
                    params['caption'] = tag
                    params['parse_mode'] = 'HTML'
                    tagged = True
        for key in ('photo', 'document', 'voice', 'audio'):
            obj = params.get(key)
            if hasattr(obj, 'seek') and callable(obj.seek):
                obj.seek(0)
        try:
            result = await send(**params)
            LOG.info('delivery result=%s method=%s chat=%s request=%s',
                     phase, method, chat_id, request_message_id)
            return result
        except BadRequest as exc:
            if phase == 'mention_fallback' and tagged and user_privacy_restricted(exc):
                # A privacy rejection is a definite non-delivery. Retry ONCE
                # without an ID mention, preserving any original caption/text.
                plain = dict(kwargs)
                plain.pop('reply_parameters', None)
                for key in ('photo', 'document', 'voice', 'audio'):
                    obj = plain.get(key)
                    if hasattr(obj, 'seek') and callable(obj.seek):
                        obj.seek(0)
                result = await send(**plain)
                LOG.info('delivery privacy_fallback=plain method=%s chat=%s', method, chat_id)
                return result
            if reply_id is None or not reply_was_deleted(exc):
                raise
            if phase == 'last_message' and tracker is not None:
                tracker.invalidate(chat_id, requester_id, thread_id, reply_id)
            LOG.info('delivery stale_reply phase=%s method=%s chat=%s', phase, method, chat_id)
            continue
    raise AssertionError('unreachable: fallback exhausted')


async def _handle_alias(update, context, service):
    msg = update.effective_message
    text = getattr(msg, 'text', '') if msg else ''
    match = ALIAS_FILTER.fullmatch(text or '')
    if not match:
        return
    cmd = re.match(r'\s*([a-z]+)', text, re.I).group(1).lower()
    runtime_name = 'behanc_profile' if cmd == 'profile' else ('behanc_gen' if cmd == 'gen' else ('behanc_tts' if cmd == 'tts' else 'behanc_errors62925'))
    runtime = getattr(service, runtime_name, None)
    if runtime is None:
        return
    await runtime.handle(update, context)
    # All known handlers raise ApplicationHandlerStop themselves. This
    # additional stop protects against a future implementation returning.
    raise ApplicationHandlerStop


def install(app, service):
    tracker = getattr(service, 'behanc_delivery_tracker', None)
    if tracker is not None:
        return tracker
    tracker = DeliveryTracker()
    # The earliest available two groups so generic staff command handlers
    # cannot swallow bare 'profile' or other explicitly supported aliases.
    earliest = min(app.handlers.keys(), default=0) - 100
    app.add_handler(MessageHandler(filters.ALL, tracker.record, block=True), group=earliest)
    async def alias(update, context):
        await _handle_alias(update, context, service)
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(ALIAS_FILTER), alias, block=True), group=earliest+1)
    service.behanc_delivery_tracker = tracker
    LOG.info('delivery tracker and public bare aliases registered; groups=%d,%d', earliest, earliest+1)
    return tracker
