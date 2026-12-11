"""Behanc house style for outgoing text (the clean "Perks" look).

Applied once, at the Bot API layer, to every message text and caption:

* A shouting header such as ``QUIZ | MATÉRIAS`` becomes ``Quiz · matérias``:
  lower case, first letter upper case, acronyms (XP, API, MP4...) kept.
* The ``|`` separator becomes ``·`` everywhere in plain lines.

Every change keeps the exact length of the text, so Telegram entities and
HTML tags stay valid. Markdown messages are left untouched. Set
BEHANC_TEXT_STYLE=0 to switch it off.
"""
from __future__ import annotations

import os
import re

ENABLED = os.environ.get('BEHANC_TEXT_STYLE', '1').strip().lower() not in ('0', 'off', 'false', 'no')

# Words that must keep their capitals once a header is lowered.
KEEP = {
    'API', 'ID', 'IDS', 'XP', 'MB', 'GB', 'KB', 'URL', 'HTTPS', 'HTTP', 'MP4', 'MP3', 'FPS',
    'RAM', 'CPU', 'OCR', 'TTS', 'DM', 'IA', 'AI', 'PDF', 'HD', 'FFMPEG', 'SQLITE', 'UTC',
    'GC', 'VIP', 'DJ', 'TV', 'OK', 'NSFW', 'GIF', 'PNG', 'JPG', 'JPEG', 'WEBP', 'YT', 'BR', 'EUA',
}
PROPER = {'BEHANC': 'Behanc', 'MTPROTO': 'MTProto', 'TELEGRAM': 'Telegram', 'TELEGRAPH': 'Telegraph',
          'YOUTUBE': 'YouTube', 'SOUNDCLOUD': 'SoundCloud', 'SPOTIFY': 'Spotify', 'MEGA': 'MEGA',
          'WHISPER': 'Whisper', 'GOOGLE': 'Google', 'PIX': 'Pix'}

_TAG = re.compile(r'(<[^>]{0,200}>)')
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


def _shouting(plain: str) -> bool:
    letters = [c for c in plain if c.isalpha()]
    if len(letters) < 3:
        return False
    upper = sum(1 for c in letters if c.isupper())
    return upper / len(letters) >= 0.85


def _lower_word(match, state):
    word = match.group(0)
    key = word.upper()
    if key in PROPER and len(PROPER[key]) == len(word):
        out = PROPER[key]
    elif key in KEEP:
        out = word
    else:
        out = word.lower()
    if not state['first'] and out == word.lower():
        out = out[:1].upper() + out[1:]
    state['first'] = True
    return out if len(out) == len(word) else word


def _header(line: str) -> str:
    state = {'first': False}
    parts = _TAG.split(line)
    for i, part in enumerate(parts):
        if i % 2 == 0 and part:
            parts[i] = _WORD.sub(lambda m: _lower_word(m, state), part)
    return ''.join(parts)


def _separators(line: str) -> str:
    parts = _TAG.split(line)
    for i, part in enumerate(parts):
        if i % 2 == 0:
            parts[i] = part.replace(' | ', ' · ')
    return ''.join(parts)


_CODE = re.compile(r'(<(pre|code)\b[^>]*>.*?</\2>)', re.S | re.I)


def style(text, parse_mode=None):
    if not ENABLED or not isinstance(text, str) or not text:
        return text
    mode = str(parse_mode or '').lower()
    if 'markdown' in mode:
        return text
    if 'html' in mode and '<' in text:
        # Never touch what sits inside <code> or <pre>.
        pieces = _CODE.split(text)
        out, i = [], 0
        while i < len(pieces):
            out.append(_style_plain(pieces[i]))
            if i + 1 < len(pieces):
                out.append(pieces[i + 1])  # the whole code/pre element
            i += 3
        result = ''.join(out)
        return result if len(result) == len(text) else text
    return _style_plain(text)


def _style_plain(text):
    lines = text.split('\n')
    for i, line in enumerate(lines):
        if not line or line.lstrip().startswith(('http://', 'https://', '/')):
            continue
        plain = _TAG.sub('', line)
        # Only real headers ("QUIZ | MATÉRIAS", "STATUS:") are lowered, so a
        # user's own shouting that the bot echoes back is kept as written.
        header = (' | ' in plain or ' · ' in plain or plain.rstrip().endswith(':')) and len(plain) <= 80
        new = _header(line) if header and _shouting(plain) else line
        new = _separators(new)
        if len(new) == len(line):
            lines[i] = new
    result = '\n'.join(lines)
    return result if len(result) == len(text) else text


# --------------------------------------------------------------------------
# Perks-like emphasis: bold title line, italic hints.
# --------------------------------------------------------------------------
import html as _html

_HINT = re.compile(r'^\s*(Uso|Use|Usage|Dica|Tip|Obs|Nota|Note|Exemplo|Example)\b', re.I)
LIMITS = {'text': 4096, 'caption': 1024}


def _is_title(original: str, line: str, lines) -> bool:
    """A title is a real header ("SCREEN | LIVE") or a short line set apart by a
    blank line. Free text, such as AI answers, is never bolded by accident."""
    plain = line.strip()
    if len(lines) < 2 or not 2 <= len(plain) <= 48 or plain.endswith(('.', ',', ';', '?', '!', ':')):
        return False
    if plain.startswith(('/', 'http', '•', '-', '›')):
        return False
    header = ' | ' in original or ' · ' in original or _shouting(original)
    return header or (len(plain) <= 32 and not lines[1].strip())


def decorate(text, parse_mode=None, kind='text'):
    """Return (text, parse_mode). Plain messages become HTML with a bold title
    and italic hints; anything already formatted is only restyled."""
    if not ENABLED or not isinstance(text, str) or not text.strip():
        return text, parse_mode
    mode = str(parse_mode or '').lower()
    if parse_mode is not None and 'html' not in mode:
        return style(text, parse_mode), parse_mode
    if 'html' in mode:
        return style(text, parse_mode), parse_mode
    styled = style(text, None)
    lines = styled.split('\n')
    first_original = text.split('\n', 1)[0]
    out = []
    for i, line in enumerate(lines):
        safe = _html.escape(line, quote=False)
        if i == 0 and _is_title(first_original, line, lines):
            safe = f'<b>{safe}</b>'
        elif _HINT.match(line):
            safe = f'<i>{safe}</i>'
        out.append(safe)
    result = '\n'.join(out)
    if len(result) > LIMITS.get(kind, 4096):
        return styled, parse_mode  # too long once escaped: keep it plain
    return result, 'HTML'
