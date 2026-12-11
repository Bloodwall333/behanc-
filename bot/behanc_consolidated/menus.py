"""Reconcile the existing publisher; never start another menu worker."""
from __future__ import annotations
import json
import sys

RETIRED = frozenset({'xp', 'rank', 'rankings'})
PUBLIC = frozenset('start help play music screen download dw str shitpost memes videonews im msg actv w d cw qw who v q f quiz quizmed quizhard quizeasy quiztopics ship afk meow translate trs tts ping cf chess bet'.split())
ADMIN = frozenset('antispam delc settings config service pin unpin'.split())
DESCRIPTIONS = {'shitpost': 'Memes e vídeos relacionados ao grupo', 'memes': 'Memes e vídeos relacionados ao grupo',
    'play': 'Pesquisar e tocar uma faixa', 'music': 'Consultar a reprodução',
    'screen': 'Transmitir vídeo na chamada', 'im': 'Consultar nível e experiência',
    'afk': 'Definir ausência temporária', 'q': 'Criar uma citação visual',
    'dw': 'Baixar mídia pública', 'str': 'Converter mídia em áudio'}
ENGLISH = {'shitpost': 'Memes and matching short videos', 'memes': 'Memes and matching short videos',
    'play': 'Find and play a track', 'music': 'View current playback',
    'screen': 'Broadcast a video', 'im': 'View level and experience',
    'afk': 'Set temporary absence', 'q': 'Create a quote image',
    'dw': 'Download public media', 'str': 'Convert media to audio'}
_app = None


def bind(app):
    global _app
    _app = app
    for group, handlers in list(app.handlers.items()):
        for handler in list(handlers):
            commands = set(getattr(handler, 'commands', ()))
            if commands & RETIRED:
                keep = commands - RETIRED
                if keep:
                    handler.commands = frozenset(keep)
                else:
                    app.remove_handler(handler, group)


def snapshot(app):
    rows = {}
    for group, handlers in app.handlers.items():
        for handler in handlers:
            callback = getattr(handler, 'callback', None)
            if not callable(callback):
                continue
            for name in getattr(handler, 'commands', ()):
                rows.setdefault(name, []).append({'group': group,
                    'module': getattr(callback, '__module__', ''),
                    'handler': getattr(callback, '__qualname__', type(callback).__name__)})
    return {'source': 'registered application handlers', 'remote_menu_checked': False, 'commands': rows}


def registered():
    if _app is None:
        return None
    return {n for group in _app.handlers.values() for handler in group
            if callable(getattr(handler, 'callback', None))
            for n in getattr(handler, 'commands', ())}


def reconcile(data, names=None):
    known = set(names) if names is not None else registered()
    rows = data.get('commands')
    encoded = isinstance(rows, str)
    if encoded:
        try:
            rows = json.loads(rows)
        except (ValueError, TypeError):
            return data
    if not isinstance(rows, (list, tuple)):
        return data
    scope = data.get('scope') or {'type': 'default'}
    if hasattr(scope, 'to_dict'):
        scope = scope.to_dict()
    if isinstance(scope, str):
        try:
            scope = json.loads(scope)
        except ValueError:
            return data
    scope_type = scope.get('type', 'default') if isinstance(scope, dict) else ''
    result, seen = [], set()
    for entry in rows:
        row = entry.to_dict() if hasattr(entry, 'to_dict') else entry
        if not isinstance(row, dict):
            continue
        name = row.get('command')
        if name in RETIRED or name in seen or (known is not None and name not in known):
            continue
        if not isinstance(name, str):
            continue
        result.append(row)
        seen.add(name)
    # General scopes can receive only explicitly public additions. Existing
    # owner/chat/member-specific scope policies remain with their own publisher.
    eligible = PUBLIC if scope_type in ('default', 'all_private_chats', 'all_group_chats') else (
        PUBLIC | ADMIN if scope_type in ('all_chat_administrators', 'chat_administrators') else frozenset())
    if known is not None:
        for name in sorted((eligible & known) - RETIRED - seen):
            language = str(data.get('language_code', '')).lower()
            desc = (DESCRIPTIONS if language.startswith('pt') else ENGLISH).get(name)
            if desc:
                result.append({'command': name, 'description': desc})
    out = dict(data)
    out['commands'] = json.dumps(result[:100], ensure_ascii=False) if encoded else result[:100]
    return out
