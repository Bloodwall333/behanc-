"""Presentation at the Bot API boundary. Never modifies protocol identifiers."""
from __future__ import annotations

import copy
from contextvars import ContextVar
from difflib import SequenceMatcher
import html
import re

command_context = ContextVar('behanc62_command', default='')
preserve_content = ContextVar('behanc62_preserve_content', default=False)
_URL = r'(?i:(?:https?://|tg://|www\.))[^\s<>\"]+'
_PROTECTED = re.compile(
    r'(<(?:pre|code)\b[^>]*>.*?</(?:pre|code)>|<[^>]+>|'
    + _URL + r'|(?<!\w)@[A-Za-z0-9_]{3,}|\b[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+|'
    r'&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z]+);)', re.S)
_DECOR = re.compile('[\U0001f1e6-\U0001f1ff\U0001f300-\U0001faff\u2600-\u27bf\ufe0e\ufe0f]')
_BRAND = re.compile(r'\bmedia[ _-]*guard\b', re.I)
_TRACE = re.compile(
    r'Traceback \(most recent|File [\"\x27].+?, line \d+|'
    r'\b(?:TypeError|AttributeError|NameError|KeyError|ShellError|OperationalError|'
    r'ModuleNotFoundError|RuntimeError|SourceUnavailable|NetworkError|BadRequest|Forbidden)\s*:|'
    r'\b[A-Za-z_][A-Za-z_0-9]*(?:Error|Exception)\s*:|no playable video was broadcast|ffmpeg exited', re.I)
_SECRET = re.compile(r'(?<!\d)\d{5,15}:[A-Za-z0-9_-]{25,}|\b(?:sk-proj-|gsk_)[A-Za-z0-9_-]{12,}')
_TEXT_ENDPOINTS = {
    'sendMessage': ('text',), 'editMessageText': ('text',),
    'sendPhoto': ('caption',), 'sendVideo': ('caption',),
    'sendAnimation': ('caption',), 'sendAudio': ('caption',),
    'sendVoice': ('caption',), 'sendDocument': ('caption',),
    'editMessageCaption': ('caption',), 'answerCallbackQuery': ('text',),
    'copyMessage': ('caption',), 'sendPaidMedia': ('caption',),
    'sendPoll': ('question', 'explanation'),
}


def u16(value):
    return len(value.encode('utf-16-le')) // 2


def short(value, limit=3800):
    value = str(value)
    if u16(value) <= limit:
        return value
    raw = value.encode('utf-16-le')[:max(0, limit-1)*2]
    return raw.decode('utf-16-le', errors='ignore').rstrip() + '…'


def split_html(value, limit=3500):
    """Keep balanced Telegram HTML and whole entities in every message chunk."""
    if u16(value) <= limit:
        return [value]
    chunks, current, active, size = [], [], [], 0
    for token in re.findall(r'<[^>]+>|&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z]+);|[\s\S]', value):
        closing = ''.join('</' + name + '>' for name, _ in reversed(active))
        if size + u16(token) + len(closing) > limit and current:
            chunks.append(''.join(current) + closing)
            current = [tag for _, tag in active]
            size = sum(u16(x) for x in current)
        current.append(token)
        size += u16(token)
        tag = re.match(r'<(/?)([a-zA-Z0-9-]+)(?:\s[^>]*)?>', token)
        if tag:
            name = tag[2].lower()
            if tag[1]:
                if active and active[-1][0] == name:
                    active.pop()
            elif name in {'b','strong','i','em','u','ins','s','strike','del','a','code','pre','blockquote','tg-spoiler','tg-emoji','span'}:
                active.append((name, token))
    if current:
        chunks.append(''.join(current) + ''.join('</' + name + '>' for name, _ in reversed(active)))
    return chunks


def dangerous(value):
    return bool(_TRACE.search(value) or _SECRET.search(value))


def sentence_start(value):
    """Capitalize the first visible prose letter, preserving identity tokens."""
    if re.match(r'^\s*/(?:[A-Za-z0-9_.-]+/|[A-Za-z0-9_-]+\.)', value):
        return value
    for match in re.finditer(r'<(?:pre|code)\b[^>]*>.*?</(?:pre|code)>|<[^>]+>|' + _URL + r'|@[A-Za-z0-9_]+|&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z]+);|[\s\S]', value, re.S):
        token = match[0]
        if token.startswith('<') and not token.startswith(('<code', '<pre')):
            continue
        if len(token) > 1:
            # A leading URL, mention, code snippet or entity is intentional data.
            return value
        if token.isalpha():
            return value[:match.start()] + token + value[match.end():]
    return value


def _visible(value):
    return html.unescape(re.sub(r'<[^>]*>', '', value)).strip()


def _tighten(part):
    """Keep a blank line only where it separates real sections.

    A gap survives before a bold heading or around long prose paragraphs;
    every other gap between short lines is collapsed into one tight block.
    """
    blocks = [b.strip('\n') for b in re.split(r'\n{2,}', part)]
    if len(blocks) < 2:
        return part
    out = blocks[0]
    for prev, cur in zip(blocks, blocks[1:]):
        if not cur:
            continue
        heading = cur.lstrip().startswith('<b>') and '\n' in prev
        prose = max(len(_visible(x)) for x in prev.split('\n')[-1:] + cur.split('\n')[:1]) > 180
        out += ('\n\n' if heading or prose else '\n') + cur
    return out


def compact(value):
    """Short notices have no paragraph gaps; longer ones keep only section gaps."""
    parts = re.split(r'(<(?:pre|code|blockquote)\b[^>]*>.*?</(?:pre|code|blockquote)>)', value, flags=re.S)
    short_notice = len(_visible(value)) <= 360
    for i in range(0, len(parts), 2):
        part = re.sub(r'[ \t]+\n', '\n', parts[i])
        part = re.sub(r'\n[ \t]+', '\n', part)
        part = re.sub(r'\n{3,}', '\n\n', part)
        part = re.sub(r'\n{2,}', '\n', part) if short_notice else _tighten(part)
        parts[i] = part
    return ''.join(parts).strip()


def music_notice(value):
    """Collapse known music notifications, without guessing facts or statuses."""
    if '<' in value:
        return value
    parts = [part.strip() for part in re.split(r'[\n│┃|·]+', value) if part.strip()]
    if not parts or parts[0].casefold() != 'music' or len(parts) < 2:
        return value
    state = parts[1]
    rest = parts[2:]
    queued = re.fullmatch(r'queued\s*#?(\d+)', state, re.I)
    simple = {
        'searching':'Finding your track.',
        'preparing':'Preparing your audio.',
        'paused.':'Music paused.', 'paused':'Music paused.',
        'resumed.':'Music resumed.', 'resumed':'Music resumed.',
        'stopped. queue cleared.':'Music stopped; the queue is clear.',
        'skipping current track.':'Skipping the current track.',
    }
    if state.casefold() in simple:
        return simple[state.casefold()]
    if not queued and state.casefold() != 'ready':
        return value
    duration, source = None, None
    if rest and re.fullmatch(r'\d{1,3}:\d{2}(?::\d{2})?', rest[-1]):
        duration = rest.pop()
    if rest and rest[-1].casefold() in {'youtube','soundcloud','spotify','telegram','local','bandcamp'}:
        source = rest.pop()
    if not rest:
        return value
    track = ', '.join(rest)
    details = ', '.join(v for v in (duration, source) if v)
    suffix = ' (' + details + ')' if details else ''
    return ('Added to queue at position '+queued[1]+': ' if queued else 'Audio ready: ') + track + suffix + '.'


def status_notice(value):
    """A short sentence for known status headings, retaining every progress field."""
    if '<' in value or len(value) > 480 or re.search(_URL, value):
        return value
    parts = [p.strip() for p in re.split(r'[\n│┃|·]+', re.sub(r'\s+/\s+', '\n', value)) if p.strip()]
    if parts and _BRAND.fullmatch(parts[0]):
        parts.pop(0)
    if len(parts) < 2:
        return value
    category, state = parts[0].casefold(), parts[1].casefold().rstrip('.')
    messages = {
        ('download','preparing'):'Preparing your download.',
        ('download','downloading'):'Downloading your file.',
        ('download','uploading'):'Sending your file.',
        ('download','ready'):'Download ready.',
        ('download','complete'):'Download complete.',
        ('download','completed'):'Download complete.',
        ('screen','preparing'):'Preparing your video.',
        ('screen','downloading'):'Downloading the video.',
        ('screen','uploading'):'Sending the video.',
        ('screen','ready'):'Video ready.',
        ('screen','busy'):'A video transfer is already running.',
        ('guard','on'):'Guard enabled.',
        ('guard','off'):'Guard disabled.',
        ('call','connected'):'Call connected locally.',
        ('voice','connected'):'Call connected locally.',
        ('call','disconnected'):'Call disconnected.',
        ('quiz','preparing'):'Preparing your quiz.',
        ('quiz','loading'):'Loading your quiz.',
        ('translation','processing'):'Translating your text.',
        ('music','unavailable'):'Music unavailable.',
        ('screen','unavailable'):'Video unavailable.',
    }
    heading = messages.get((category, state))
    if heading is None:
        return value
    if category == 'screen' and state == 'busy' and len(parts) == 3:
        return parts[2].rstrip('.') + '.'
    details = [part.rstrip('.') for part in parts[2:]]
    return heading + (' ' + '; '.join(details) + '.' if details else '')


def clean(value, commands=(), *, preserve=False, semantic=False, initial=True):
    if not isinstance(value, str) or not value:
        return value
    if preserve:
        return value
    if not semantic:
        value = re.sub(r'^\s*(?:media[ _-]*guard|behanc)\s*(?:[│┃|·/]\s*|\n)(?=\S)', '', value, flags=re.I)
        value = status_notice(music_notice(value))
    names = frozenset(commands)
    # Filesystem references are data too. Protect absolute paths with at least
    # one further segment, while leaving command references such as /play free.
    paths = {}
    def keep_path(match):
        key = 'BEHANC_PATH_TOKEN_' + str(len(paths))
        paths[key.lower()] = match[0]
        return key
    value = re.sub(r'(?<![\w/:])/(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+|(?<![\w/:])/[A-Za-z0-9_-]+\.[A-Za-z0-9.]+', keep_path, value)
    def code_command(match):
        name = match[1].lower()
        return '<code>' + name + match[2] + '</code>' if name in names else match[0]
    value = re.sub(r'<code>/([A-Za-z0-9_]{1,32})([^<]*)</code>', code_command, value)

    def fragment(part):
        if semantic:
            return part
        part = _BRAND.sub('behanc', part)
        # Strip only registered command prefixes, never file paths or URL slashes.
        def bare(match):
            name = match.group(1).lower()
            return name if name in names else match.group(0)
        part = re.sub(r'(?<![\w/:])/(\w{1,32})(?:@[A-Za-z0-9_]+)?\b', bare, part)
        part = _DECOR.sub('', part)
        part = re.sub(r'[—–]+', ', ', part)
        part = re.sub(r'\s+/\s+', ', ', part)
        # Line-leading list markers go first, otherwise they become a stray ", ".
        part = re.sub(r'(?m)^[ \t]*(?:[•·▪▸►◆◇★☆✓✗‣◦∙]+|[-*](?=\s))[ \t]*', '', part)
        part = re.sub(r'[ \t]*[│┃|·•∙◦]+[ \t]*$', '', part, flags=re.M)
        part = re.sub(r'[ \t]*[│┃|·•∙◦]+[ \t]*', ', ', part)
        part = re.sub(r'(?m)^\s*[-=]{3,}\s*$', '', part)
        part = re.sub(r'[ \t]{2,}', ' ', part)
        part = re.sub(r'\s+,', ',', part)
        return part

    pieces = _PROTECTED.split(value)
    text = ''.join(piece if i % 2 else fragment(piece) for i, piece in enumerate(pieces))
    text = compact(text) if not semantic else text.strip()
    for key, path in paths.items():
        text = text.replace(key, path)
    return sentence_start(text) if initial else text


def rebase_entities(before, after, entities):
    """Rebase Telegram UTF-16 offsets after text edits, including astral characters."""
    if before == after:
        return entities
    a_units = [0]
    for char in before:
        a_units.append(a_units[-1] + u16(char))
    b_units = [0]
    for char in after:
        b_units.append(b_units[-1] + u16(char))
    old_pos = {u: i for i, u in enumerate(a_units)}
    boundary = {}
    for tag, a0, a1, b0, b1 in SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes():
        if tag == 'equal':
            for i in range(a0, a1+1):
                boundary[i] = b0 + i-a0
        else:
            for i in range(a0, a1+1):
                boundary[i] = b0 + ((i-a0)*(b1-b0)//max(1, a1-a0))
    result = []
    for entity in entities or ():
        spec = entity.to_dict() if hasattr(entity, 'to_dict') else dict(entity)
        start = old_pos.get(spec.get('offset'))
        end = old_pos.get(spec.get('offset', 0)+spec.get('length', 0))
        if start is None or end is None:
            continue
        left, right = boundary.get(start, 0), boundary.get(end, len(after))
        if right <= left or spec.get('type') == 'bot_command':
            continue
        original = before[start:end]
        # Notice templates can move an intact track/title. Prefer its actual
        # occurrence over an approximate diff boundary (which may include spaces).
        found = list(re.finditer(re.escape(original), after)) if original else []
        if not found and original:
            found = list(re.finditer(re.escape(original), after, flags=re.I))
        if found:
            match = min(found, key=lambda m:abs(m.start()-left))
            left, right = match.span()
        else:
            if original and not original[0].isspace():
                while left < right and after[left].isspace():
                    left += 1
            if original and not original[-1].isspace():
                while right > left and after[right-1].isspace():
                    right -= 1
        if right <= left:
            continue
        spec['offset'], spec['length'] = b_units[left], b_units[right]-b_units[left]
        # RequestParameter serializes nested TelegramObjects; keep their proper type.
        from telegram import MessageEntity
        result.append(MessageEntity.de_json(spec, None))
    return tuple(result)


def _rewrite(value, commands):
    """Change labels recursively; keep callback_data, links, file IDs and prices exact."""
    if hasattr(value, 'to_dict'):
        value = value.to_dict()
    if isinstance(value, dict):
        return {k: (clean(v, commands) if k in ('text', 'title', 'description') and isinstance(v, str)
                    else _rewrite(v, commands) if isinstance(v, (dict, list, tuple))
                    else v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_rewrite(v, commands) for v in value]
    return value


def format_request(endpoint, data, commands, issue):
    """Copy-on-write; an outgoing media stream is never read, copied or consumed."""
    # BEHANC_CONSOLIDATED_1_MENUS: augment the existing publisher only.
    if endpoint == 'setMyCommands':
        from ..behanc_consolidated.menus import reconcile
        data = reconcile(data, commands)
    result = dict(data)
    preserve = preserve_content.get()
    if endpoint == 'setMyCommands':
        rows, seen = [], set()
        for item in result.get('commands') or ():
            spec = item.to_dict() if hasattr(item, 'to_dict') else dict(item)
            name = str(spec.get('command', '')).lstrip('/').lower()
            if not re.fullmatch('[a-z0-9_]{1,32}', name) or name in seen:
                continue
            seen.add(name)
            rows.append({'command': name, 'description': short(clean(str(spec.get('description') or name), commands), 256) or name})
            if len(rows) == 100:
                break
        from telegram import BotCommand
        result['commands'] = [BotCommand(**row) for row in rows]
        return result
    for field in _TEXT_ENDPOINTS.get(endpoint, ()):
        value = result.get(field)
        if not isinstance(value, str):
            continue
        # A complete structured diagnostic must be an owner-only file, never an inline leak.
        if field in ('text', 'caption') and dangerous(value):
            ref = issue('outgoing_diagnostic', value, result.get('chat_id'))
            revised = 'This request could not be completed.\nreference ' + ref
            result.pop('entities' if field == 'text' else 'caption_entities', None)
            result['parse_mode'] = None
        else:
            revised = clean(value, commands, preserve=preserve, semantic=field in ('question','explanation'))
            key = {'text':'entities','caption':'caption_entities','question':'question_entities',
                   'explanation':'explanation_entities'}.get(field)
            if key and result.get(key):
                result[key] = rebase_entities(value, revised, result[key])
        result[field] = revised or ('Behanc' if field in ('text', 'question') else None)
    if command_context.get() == 'v' and endpoint in ('sendPhoto', 'sendDocument', 'sendAnimation', 'sendVideo'):
        result['caption'] = None
        result['caption_entities'] = None
    if endpoint == 'sendPoll':
        options = result.get('options')
        if options:
            converted = []
            for opt in options:
                spec = opt.to_dict() if hasattr(opt, 'to_dict') else ({'text': opt} if isinstance(opt, str) else dict(opt))
                spec['text'] = clean(spec['text'], commands, preserve=preserve, semantic=True, initial=False)
                if spec.get('text_entities'):
                    old_text = opt.text if hasattr(opt, 'text') else opt.get('text', '')
                    spec['text_entities'] = rebase_entities(old_text, spec['text'], spec['text_entities'])
                from telegram import InputPollOption
                converted.append(InputPollOption(**spec))
            # Do not collapse distinct choices to identical strings.
            if len({v.text for v in converted}) == len(converted):
                result['options'] = converted
    if result.get('reply_markup'):
        result['reply_markup'] = _rewrite(result['reply_markup'], commands)
    if endpoint in ('sendMediaGroup', 'editMessageMedia'):
        key = 'media'
        media = result.get(key)
        def item(value):
            if not hasattr(value, 'caption'):
                return value
            revised = copy.copy(value)
            old = getattr(value, 'caption', None)
            if old:
                new = clean(old, commands, preserve=preserve)
                if dangerous(old):
                    new = 'Media unavailable.\nreference ' + issue('outgoing_diagnostic', old, result.get('chat_id'))
                with revised._unfrozen():
                    revised.caption = new
                    revised.caption_entities = rebase_entities(old, new, getattr(value, 'caption_entities', None))
            return revised
        result[key] = [item(x) for x in media] if isinstance(media, (tuple, list)) else item(media)
    if endpoint in ('answerInlineQuery', 'answerWebAppQuery'):
        key = 'results' if endpoint == 'answerInlineQuery' else 'result'
        values = result.get(key)
        def inline(value):
            spec = value.to_dict() if hasattr(value, 'to_dict') else dict(value)
            for field in ('title','description','caption'):
                if isinstance(spec.get(field), str):
                    spec[field] = clean(spec[field], commands, preserve=preserve)
            content = spec.get('input_message_content')
            if isinstance(content, dict) and isinstance(content.get('message_text'), str):
                content = dict(content)
                old = content['message_text']
                new = clean(old, commands, preserve=preserve)
                if dangerous(old):
                    new = 'This result is unavailable.\nreference ' + issue('inline_diagnostic', old)
                    content.pop('entities', None)
                    content['parse_mode'] = None
                elif content.get('entities'):
                    content['entities'] = rebase_entities(old, new, content['entities'])
                content['message_text'] = new
                spec['input_message_content'] = content
            if spec.get('reply_markup'):
                spec['reply_markup'] = _rewrite(spec['reply_markup'], commands)
            return spec
        if values:
            result[key] = [inline(v) for v in values] if isinstance(values, (tuple, list)) else inline(values)
    return result


def card(title, *paragraphs):
    title = sentence_start(html.escape(title.lower()))
    blocks = [str(x).strip() for x in paragraphs if x and str(x).strip()]
    if not blocks:
        return '<b>' + title + '</b>'
    plain = [html.unescape(re.sub(r'<[^>]*>', '', x)) for x in blocks]
    # One short explanatory sentence belongs next to its heading.
    if all('\n' not in x for x in blocks) and sum(len(x) for x in plain) <= 300:
        punctuation = '' if title.endswith(('.', '?', '!', ':')) else '.'
        return '<b>' + title + punctuation + '</b> ' + ' '.join(blocks)
    return '<b>' + title + '</b>\n' + '\n'.join(blocks)

