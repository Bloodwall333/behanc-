"""Drop unknown or retired names from outgoing menus; never add any."""
from __future__ import annotations
import json

RETIRED = frozenset({'xp', 'rank', 'rankings'})
PUBLIC = frozenset('start help play music screen download dw str shitpost memes videonews im msg actv w d cw qw who v q f quiz quizmed quizhard quizeasy quiztopics ship afk meow translate trs tts ping cf chess bet'.split())
ADMIN = frozenset('antispam delc settings config service pin unpin'.split())
DESCRIPTIONS = {'shitpost': 'group memes and videos', 'memes': 'group memes and videos',
    'play': 'search and play a track', 'music': 'what is playing',
    'screen': 'stream video in the call', 'im': 'your level and xp',
    'afk': 'set yourself away', 'q': 'make a quote image',
    'dw': 'download public media', 'str': 'turn media into audio'}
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
    # The only menu publisher is final_core_v62775/menus.py: nothing is added here.
    out = dict(data)
    out['commands'] = json.dumps(result[:100], ensure_ascii=False) if encoded else result[:100]
    return out
