"""BEHANC 6.29.07: explicit inline/message routing without AI/TRS/whisper overlap.

Handler priority is earlier than generic inline search; no parallel answerInlineQuery.
No foreign handler, permission policy, or AI provider is replaced.
"""
from __future__ import annotations
import asyncio
import logging
import os
import re
from telegram.ext import ApplicationHandlerStop, InlineQueryHandler, MessageHandler, filters

LOG = logging.getLogger('behanc.inline107')
NAME = r'@[A-Za-z][A-Za-z0-9_]{4,31}'
DIRECT = re.compile(rf'^(?:ws\s+)?({NAME})\s+\S', re.IGNORECASE)
TRANSLATE = re.compile(r'^trs(?:\s|$)', re.IGNORECASE)
OPAQUE = re.compile(r'^ws\s+[A-Za-z0-9_-]{20,30}\s+\S', re.IGNORECASE)
WS_PREFIX = re.compile(r'^ws(?:\s|$)', re.IGNORECASE)
INTERROGATIVE = re.compile(
    r'^(?:como|qual(?:es|is)?|quais|quem|onde|quando|quanto(?:s|as)?|'
    r'por\s+que|porque|o\s+que|ser[aá]\s+que|[eé]\s+poss[ií]vel|'
    r'what|why|how|when|where|who|which|whose|can|could|should|'
    r'qui|que|comment|pourquoi|quand|où|d[oó]nde|cu[aá]ndo|qu[eé])\b', re.I)
OTHER_INLINE_PREFIXES = frozenset({'img','image','images','atlas','visual','foto','photo'})


def question(text):
    text = str(text or '').strip()
    if len(text) < 4 or len(text) > 250:
        return False
    # Never feed a translator request to AI just because the text has a '?'.
    if TRANSLATE.match(text) or WS_PREFIX.match(text):
        return False
    if text.endswith(('?', '？', '؟')) or text.startswith('¿'):
        return True
    return bool(INTERROGATIVE.match(text) and len(text.split()) >= 3)


def route_inline(value):
    value = str(value or '').strip()
    if 'http://' in value or 'https://' in value:
        return 'other'  # a link: the inline downloader (dw_v62752) answers it
    if TRANSLATE.match(value):
        return 'trs'
    if DIRECT.match(value) or OPAQUE.match(value):
        return 'whisper'
    if WS_PREFIX.match(value) or value.startswith('@'):
        return 'empty'  # Incomplete recipient: never call AI.
    if question(value):
        return 'ai'
    if value and value.split(None, 1)[0].lower() in OTHER_INLINE_PREFIXES:
        return 'other'
    return 'empty'


class Router:
    def __init__(self, service):
        self.service = service
        self._username = None

    async def _call(self, route, update, context):
        if route == 'trs':
            item = getattr(self.service, 'trs_v6277', None)
            return getattr(item, 'inline', None)
        if route == 'whisper':
            item = getattr(self.service, 'behanc_whisper87', None)
            return getattr(item, 'inline', None)
        return None

    async def inline(self, update, context):
        q = update.inline_query
        if q is None:
            return
        route = route_inline(q.query)
        if route in ('ai', 'other'):
            return  # Existing AI or Visual Atlas handlers can handle it.
        if route == 'empty':
            try:
                await q.answer([], cache_time=0, is_personal=True)
            except Exception as exc:
                LOG.debug('inline empty answer failed: %s',type(exc).__name__)
            raise ApplicationHandlerStop
        target = getattr(self.service, 'trs_v6277' if route == 'trs' else 'behanc_whisper87', None)
        callback = getattr(target, 'inline', None)
        try:
            if callable(callback):
                if route == 'whisper':
                    # Preserve the existing Whisper presentation bypass when
                    # invoked through this earlier router instead of _safe().
                    try:
                        from ..behanc_v62862.presentation import preserve_content
                    except ImportError:
                        await callback(update, context)
                    else:
                        token = preserve_content.set(True)
                        try:
                            await callback(update, context)
                        finally:
                            preserve_content.reset(token)
                else:
                    await callback(update, context)
            else:
                LOG.warning('inline route unavailable: %s', route)
                await q.answer([], cache_time=0, is_personal=True)
        except ApplicationHandlerStop:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('inline routing failed: %s %s', route, type(exc).__name__)
            # Avoid a second answer attempt when a handler may have answered.
        raise ApplicationHandlerStop

    async def bot_name(self):
        if self._username:
            return self._username
        bot = getattr(self.service,'bot',None)
        name = getattr(bot, 'username', None) or os.environ.get('BEHANC_BOT_USERNAME')
        if not name and bot is not None and callable(getattr(bot, 'get_me', None)):
            try:
                me = await asyncio.wait_for(bot.get_me(), timeout=2)
                name = getattr(me, 'username', None)
            except (Exception, asyncio.TimeoutError):
                return ''
        if name and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}',name.lstrip('@')):
            self._username = name.lstrip('@')
        return self._username or ''

    async def mention(self, update, context):
        msg = update.effective_message
        if not msg or not getattr(msg, 'text', None):
            return
        content = msg.text.strip()
        if not content or '@' not in content or content.startswith('/'):
            return
        username = await self.bot_name()
        if not username:
            return
        match = re.search(r'(?<![\w@])@'+re.escape(username)+r'(?=\s|$|[^\w])',content, re.I)
        if not match:
            return
        rest = content[match.end():].strip()
        if TRANSLATE.match(rest):
            trs = getattr(self.service, 'trs_v6277', None)
            callback = getattr(trs, 'mention', None)
            if callable(callback):
                try:
                    await callback(update, context)
                except ApplicationHandlerStop:
                    raise
                except Exception as exc:
                    LOG.warning('trs mention handler failed (%s)',type(exc).__name__)
            raise ApplicationHandlerStop  # Never let @bot trs reach the AI handler.
        if not rest or rest.startswith(("/", "@")):  # BEHANC_PROFILE_REPAIR_62922_ROUTER
            # Mention without a question is not an instruction for AI.
            # Keep normal commands outside this branch untouched.
            raise ApplicationHandlerStop
        LOG.info('AI_MENTION_ROUTED chat=%s msg=%s',msg.chat_id,msg.message_id)
        # A real question is permitted to fall through to the existing AI.


def install(app, service):
    """Install after permission handlers; prior to the old Whisper/TRS/AI handlers."""
    if getattr(service, '_behanc_inline107', None) is not None:
        return service._behanc_inline107
    router = Router(service)
    app.add_handler(InlineQueryHandler(router.inline), group=-1_900_000)
    # The prior command guard is in group -1000002: avoid intercepting it.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, router.mention), group=-1_000_001)
    service._behanc_inline107=router
    LOG.info('INLINE107 routing enabled: whisper only with recipient, trs exclusive, ai questions only')
    return router
