"""Telegram inline TRS and explicit mention/reply translation with bounded I/O.

Only user-initiated translation; it never scans or stores other group messages.
Provider processing is remote, through the existing MediaGuard Web service.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import io
import logging
import os
import re
import shutil
import time
import unicodedata
from pathlib import Path
from telegram import InlineQueryResultArticle, InputTextMessageContent
from telegram.error import BadRequest, TelegramError
from telegram.ext import InlineQueryHandler, MessageHandler, filters

LOG = logging.getLogger('media_guard.trs_v6277')

# Telegram displays full language names. Multiple human spellings are accepted.
LANGUAGES = {
    'pt': ('Português', 'pt', 'portugues', 'portuguese', 'br', 'pt-br', 'portugal'),
    'en': ('Inglês', 'en', 'ingles', 'english', 'eng'),
    'ru': ('Russo', 'ru', 'russo', 'russian', 'russia', 'russo', 'russian language'),
    'es': ('Espanhol', 'es', 'espanhol', 'spanish', 'espanol'),
    'fr': ('Francês', 'fr', 'frances', 'french'),
    'de': ('Alemão', 'de', 'alemao', 'german', 'deutsch'),
    'it': ('Italiano', 'it', 'italiano', 'italian'),
    'ja': ('Japonês', 'ja', 'japones', 'japanese', 'jp'),
    'ko': ('Coreano', 'ko', 'coreano', 'korean'),
    'zh': ('Chinês', 'zh', 'chines', 'chinese', 'mandarin', 'zh-cn', 'zh-tw'),
    'ar': ('Árabe', 'ar', 'arabe', 'arabic'),
    'uk': ('Ucraniano', 'uk', 'ucraniano', 'ukrainian'),
    'tr': ('Turco', 'tr', 'turco', 'turkish'),
    'hi': ('Hindi', 'hi', 'hindi'),
    'nl': ('Holandês', 'nl', 'holandes', 'dutch'),
    'pl': ('Polonês', 'pl', 'polones', 'polish'),
    'sv': ('Sueco', 'sv', 'sueco', 'swedish'),
    'he': ('Hebraico', 'he', 'hebraico', 'hebrew', 'iw'),
    'id': ('Indonésio', 'id', 'indonesio', 'indonesian'),
    'vi': ('Vietnamita', 'vi', 'vietnamita', 'vietnamese'),
    'fa': ('Persa', 'fa', 'persa', 'farsi', 'persian'),
    'th': ('Tailandês', 'th', 'tailandes', 'thai'),
}


def normalize(value: str) -> str:
    value = unicodedata.normalize('NFKD', str(value or ''))
    return ''.join(c for c in value if not unicodedata.combining(c)).casefold().strip()


ALIASES = {normalize(alias): code for code, (_, *aliases) in LANGUAGES.items() for alias in aliases}


def parse_query(query: str, *, is_inline: bool) -> tuple[str, str] | None:
    """Return target and text. On replies empty text means use replied message."""
    line = str(query or '').strip()
    match = re.match(r'^trs(?:\s+|$)', line, re.IGNORECASE)
    if not match:
        return None
    rest = line[match.end():].strip()
    if not rest:
        return ('en', '') if not is_inline else None
    parts = rest.split(None, 1)
    target = ALIASES.get(normalize(parts[0]))
    if not target:
        return None
    text = parts[1].strip() if len(parts) > 1 else ''
    if is_inline and not text:
        return None
    return target, text


def command_from_mention(text: str, botname: str) -> tuple[str, str] | None:
    if not botname:
        return None
    # Mention must match this bot exactly; no forwarding of unrelated commands.
    pattern = rf'(?<![\w@])@{re.escape(botname.lstrip("@"))}(?![\w])\s+(trs(?:\s+[^\r\n]*)?)\s*$'
    match = re.search(pattern, text or '', re.IGNORECASE)
    return parse_query(match.group(1), is_inline=False) if match else None


def segments(text: str, maximum: int = 420):
    """Bound provider requests while retaining paragraph breaks and whitespace."""
    remaining = text
    while remaining:
        if len(remaining) <= maximum:
            yield remaining
            break
        # Prefer whitespace / paragraph breaks; guarantee progress for long words.
        bound = max(1, max(remaining.rfind('\n', 0, maximum+1), remaining.rfind(' ', 0, maximum+1)))
        if bound < maximum // 3:
            bound = maximum
        elif remaining[bound] in (' ', '\n'):
            bound += 1
        yield remaining[:bound]
        remaining = remaining[bound:]



def provider_chunks(text: str, limit_bytes: int = 440):
    """Bound UTF-8 byte payloads for the MyMemory API without losing Unicode.

    The reply/inline presentation can contain many paragraphs; external API
    requests are segmented individually but the original paragraph separator
    is restored locally rather than trusting provider formatting.
    """
    offset = 0
    while offset < len(text):
        endpoint = min(len(text), offset + limit_bytes)
        while endpoint > offset and len(text[offset:endpoint].encode('utf-8')) > limit_bytes:
            endpoint -= 1
        if endpoint <= offset:
            raise TranslationUnavailable('unsupported oversized character')
        if endpoint < len(text):
            soft = max(text.rfind(' ', offset, endpoint),text.rfind('\n',offset,endpoint))
            if soft >= offset + 15:
                endpoint = soft + 1
        yield text[offset:endpoint]
        offset = endpoint


def message_chunks(text: str, limit: int = 3900):
    """Split Telegram messages without discarding characters."""
    yield from segments(text, limit)


class TranslationUnavailable(Exception):
    pass


class Engine:
    def __init__(self, service):
        self.s = service
        self.slots = asyncio.Semaphore(2)
        self.cache = OrderedDict()
        self.blocked_until = {}

    async def translate(self, text: str, target: str) -> str:
        text = str(text or '')
        maximum = max(500, min(12000, int(os.getenv('TRS_MAX_CHARS', '8000'))))
        if not text.strip() or len(text) > maximum:
            raise TranslationUnavailable('empty or too long')
        if target not in LANGUAGES:
            raise TranslationUnavailable('unsupported target')
        key = hashlib.sha256((target+'\0'+text).encode('utf-8')).hexdigest()
        cached = self.cache.get(key)
        if cached and cached[0] > time.monotonic():
            self.cache.move_to_end(key)
            return cached[1]
        async with self.slots:
            # Preserve blank lines even when the translation provider strips them.
            response = []
            for region in re.split(r'(\n[ \t]*\n+)', text):
                if not region.strip():
                    response.append(region)
                    continue
                for part in provider_chunks(region):
                    try:
                        async with asyncio.timeout(10):
                            piece = await self._part(part, target)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        LOG.info('TRS provider unavailable (%s)', type(exc).__name__)
                        raise TranslationUnavailable('provider unavailable') from exc
                    if not piece.strip():
                        raise TranslationUnavailable('provider returned empty text')
                    response.append(piece)
            result = ''.join(response)
            if not result.strip():
                raise TranslationUnavailable('empty translation')
            self.cache[key] = (time.monotonic() + 600, result)
            self.cache.move_to_end(key)
            while len(self.cache) > 200:
                self.cache.popitem(last=False)
            return result

    async def _part(self, part: str, target: str) -> str:
        cfg = self.s.config
        web = self.s.web
        url = (getattr(cfg, 'libretranslate_url', '') or '').rstrip('/')
        if url:
            try:
                payload = {'q':part, 'source':'auto', 'target':target, 'format':'text'}
                key = getattr(cfg, 'libretranslate_key', '')
                if key: payload['api_key'] = key
                out = await web.json(url + '/translate', method='POST', data=payload)
                answer = out.get('translatedText') if isinstance(out, dict) else None
                if isinstance(answer, str) and answer.strip():
                    return part[:len(part)-len(part.lstrip())] + answer.strip() + part[len(part.rstrip()):]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.debug('TRS LibreTranslate unavailable: %s', type(exc).__name__)
        # Use the SAME language detection used elsewhere by MediaGuard.
        from ..translation import language
        src = language(part)
        src = {'zh-cn':'zh','zh-tw':'zh','iw':'he'}.get(src.lower(), src.lower().split('-')[0])
        if src == target:
            return part
        if src == 'unknown':
            raise TranslationUnavailable('source language unknown')
        if self.blocked_until.get('mymemory', 0) > time.monotonic():
            raise TranslationUnavailable('provider cooling down')
        params = {'q':part.strip(), 'langpair':f'{src}|{target}'}
        email = getattr(cfg, 'translation_email', '')
        if email: params['de'] = email
        try:
            reply = await web.json('https://api.mymemory.translated.net/get', params=params)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if '429' in str(exc) or '403' in str(exc):
                self.blocked_until['mymemory'] = time.monotonic() + 90
            raise
        if not isinstance(reply, dict) or str(reply.get('responseStatus')) != '200' or reply.get('quotaFinished'):
            self.blocked_until['mymemory'] = time.monotonic() + 90
            raise TranslationUnavailable('provider rejected translation')
        result = (reply.get('responseData') or {}).get('translatedText', '')
        if not isinstance(result, str) or not result.strip() or 'MYMEMORY WARNING' in result.upper():
            raise TranslationUnavailable('unusable translation')
        # Providers may omit whitespace; restore most framing where possible.
        return part[:len(part)-len(part.lstrip())] + result + part[len(part.rstrip()):]


async def extract_reply_text(message, bot):
    reply = getattr(message, 'reply_to_message', None)
    if reply is None:
        return ''
    text = getattr(reply, 'text', None) or getattr(reply, 'caption', None)
    if text:
        return text
    # Telegram stickers and pictures do not expose visible writing as text.
    # OCR is optional, bounded and only triggered by a direct user request.
    sticker = getattr(reply, 'sticker', None)
    photo = getattr(reply, 'photo', None)
    if not sticker and not photo:
        return ''
    if not shutil.which('tesseract'):
        return ''
    if sticker and getattr(sticker, 'is_animated', False):
        return ''  # TGS animation needs an additional renderer.
    item = sticker if sticker else photo[-1]
    if (getattr(item, 'file_size', None) or 0) > 4_000_000:
        return ''
    try:
        async with asyncio.timeout(12):
            file = await bot.get_file(item.file_id)
            raw = bytes(await file.download_as_bytearray())
        if len(raw) > 4_000_000:
            return ''
        if sticker and getattr(sticker, 'is_video', False):
            if not shutil.which('ffmpeg'):
                return ''
            proc = await asyncio.create_subprocess_exec('ffmpeg','-hide_banner','-loglevel','error',
                '-i','pipe:0','-frames:v','1','-f','image2pipe','-vcodec','png','pipe:1',
                stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(raw), timeout=6)
            except asyncio.TimeoutError:
                proc.kill(); await proc.communicate()
                return ''
            raw = out
        # Pillow decodes static sticker WEBP into PNG for Tesseract.
        from PIL import Image, ImageOps
        file_io = await asyncio.to_thread(_be57_ocr_png, raw)
        proc = await asyncio.create_subprocess_exec('tesseract','stdin','stdout',
            '-l',os.getenv('TRS_OCR_LANGS','rus+eng'),'--psm','6',stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(file_io.getvalue()),timeout=8)
        except asyncio.TimeoutError:
            proc.kill();await proc.communicate()
            return ''
        return out.decode('utf8','replace').strip()[:8000]
    except asyncio.CancelledError:
        raise
    except (OSError, ValueError, asyncio.TimeoutError) as exc:
        LOG.debug('TRS OCR unavailable (%s)', type(exc).__name__)
        return ''


class TRS:
    def __init__(self, service):
        self.engine = Engine(service)
        self.s = service

    async def inline(self, update, context):
        inline = update.inline_query
        if inline is None:
            return
        parsed = parse_query(inline.query, is_inline=True)
        if parsed is None:
            await inline.answer([], cache_time=0, is_personal=True)
            return
        target, source = parsed
        # Typing sends one query per keystroke: translate only the last one a user sent.
        latest = self.__dict__.setdefault('_latest', {})
        uid = getattr(inline.from_user, 'id', 0)
        latest[uid] = inline.id
        await asyncio.sleep(0.6)
        if latest.get(uid) != inline.id:
            return
        latest.pop(uid, None)
        try:
            result = await self.engine.translate(source, target)
        except TranslationUnavailable:
            await inline.answer([], cache_time=0, is_personal=True)
            return
        if len(result) > 4096:
            await inline.answer([], cache_time=0, is_personal=True)
            return
        title = f'translate to {LANGUAGES[target][0]}'
        item = InlineQueryResultArticle(
            id=hashlib.sha256((target+'\0'+source).encode()).hexdigest()[:32],
            title=title,
            description=result.replace('\n', ' ')[:180],
            input_message_content=InputTextMessageContent(result),
        )
        await inline.answer([item], cache_time=0, is_personal=True)

    async def mention(self, update, context):
        message = update.effective_message
        if not message or not message.text:
            return
        try:
            me = context.bot.username
        except (AttributeError, RuntimeError):
            me = None
        if not me:
            try:
                me = (await context.bot.get_me()).username
            except (TelegramError, asyncio.TimeoutError):
                return
        parsed = command_from_mention(message.text, me or '')
        if parsed is None:
            return
        target, text = parsed
        if not text:
            text = await extract_reply_text(message, context.bot)
        if not text:
            await self._send(context.bot, message, 'no text to translate')
            return
        try:
            translated = await self.engine.translate(text, target)
        except TranslationUnavailable:
            await self._send(context.bot, message, 'translation unavailable for this text')
            return
        for piece in message_chunks(translated):
            if piece:
                await self._send(context.bot, message, piece)

    async def _send(self, bot, message, text):
        params={'chat_id':message.chat_id,'text':text,'disable_notification':True}
        topic = getattr(message, 'message_thread_id', None)
        if topic is not None:
            params['message_thread_id'] = topic
        # Reply to the original content when available, not to the disappearing
        # TRS mention. Fallback to direct send when it was deleted meanwhile.
        ref = getattr(message, 'reply_to_message', None)
        if ref:
            params['reply_to_message_id'] = ref.message_id
            try:
                return await bot.send_message(**params)
            except BadRequest as exc:
                if 'replied' not in str(exc).casefold() and 'reply message' not in str(exc).casefold():
                    raise
                params.pop('reply_to_message_id', None)
        return await bot.send_message(**params)


def install(app, service):
    """Add to an earlier handler group so unrelated /commands remain untouched."""
    trs = TRS(service)
    app.add_handler(InlineQueryHandler(trs.inline, pattern=r'(?i)^trs(?:\s|$)'), group=-9)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, trs.mention), group=-9)
    service.trs_v6277 = trs
    return trs


def _be57_ocr_png(raw):
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(raw)) as source:
        if source.width*source.height>8_000_000:
            raise ValueError('OCR image too large')
        src=ImageOps.exif_transpose(source).convert('RGB')
        out=io.BytesIO()
        src.save(out,format='PNG')
        return out
