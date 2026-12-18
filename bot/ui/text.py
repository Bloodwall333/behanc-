"""House text style for every message (docs/DESIGN.md, Text messages).

Lowercase meta, ' · ' between facts, bold only for the subject, no emoji.
Every helper escapes the values it receives and returns HTML (parse_mode='HTML').
Pass already-built HTML wrapped in Raw so it is not escaped twice.
"""
from __future__ import annotations

from html import escape
from typing import Any, Iterable

SEP = ' · '
HTML = 'HTML'


class Raw(str):
    """Already-built HTML; never escaped again."""


def esc(value: Any) -> str:
    if value is None:
        return ''
    return value if isinstance(value, Raw) else escape(str(value), quote=False)


def b(value: Any) -> Raw:
    return Raw(f'<b>{esc(value)}</b>')


def code(value: Any) -> Raw:
    return Raw(f'<code>{esc(value)}</code>')


def line(*parts: Any) -> Raw:
    return Raw(SEP.join(esc(p) for p in parts if p not in (None, '')))


def ok(subject: Any, verb: str = '', *meta: Any) -> Raw:
    """'<b>@ana</b> muted · 10 min'"""
    head = b(subject) + (' ' + esc(verb) if verb else '')
    return Raw(SEP.join([head, *(esc(m) for m in meta if m not in (None, ''))]))


def fail(what: Any, hint: Any = None, *, ref: Any = None) -> Raw:
    """"can't reach that link · try again" (+ 'ref ab12' line)."""
    text = line(what, hint)
    return Raw(text + (f'\nref {esc(ref)}' if ref else ''))


def denied(role: str = 'admins') -> Raw:
    return Raw(f'{esc(role)} only')


def usage(cmd: str, args: str = '', example: str | None = None, note: Any = None) -> Raw:
    cmd = cmd if cmd.startswith('/') else '/' + cmd
    out = b(cmd) + (' ' + esc(args) if args else '')
    if example:
        out += '\ne.g. ' + code(example if example.startswith('/') else f'{cmd} {example}')
    if note:
        out += '\n' + esc(note)
    return Raw(out)


def listing(title: Any, rows: Iterable[Any], *, meta: Any = None, numbered: bool = True,
            page: int | None = None, pages: int | None = None) -> Raw:
    head = [b(title)]
    sub = line(meta, f'page {page}/{pages}' if page and pages and pages > 1 else None)
    if sub:
        head.append(sub)
    body = []
    for i, row in enumerate(rows, 1):
        row = line(*row) if isinstance(row, (tuple, list)) else esc(row)
        body.append(f'{i}  {row}' if numbered else row)
    return Raw('\n'.join(head + body))


def kv(title: Any, pairs: Iterable[tuple[Any, Any]]) -> Raw:
    rows = [b(title)] + [line(k, v) for k, v in pairs if v is not None]
    return Raw('\n'.join(rows))


def progress(subject: Any, stage: Any, *, pct: float | None = None, done: float | None = None,
             total: float | None = None, unit: str = 'MB') -> Raw:
    amount = None
    if done is not None and total:
        amount = f'{done:.0f}/{total:.0f} {unit}'
    elif done is not None:
        amount = f'{done:.0f} {unit}'
    return ok(subject, '', stage, f'{pct:.0f}%' if pct is not None else None, amount)


def card(title: Any, *lines: Any) -> Raw:
    return Raw('\n'.join([b(title), *(esc(x) for x in lines if x not in (None, ''))]))


def dur(seconds: Any) -> str:
    try:
        s = max(0, int(seconds))
    except (TypeError, ValueError):
        return ''
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'


def size(n: Any) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ''
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit in ('B', 'KB') else f'{n:.1f} {unit}'.replace('.0 ', ' ')
        n /= 1024
    return ''


def count(n: int, word: str, plural: str | None = None) -> str:
    return f'{n} {word if n == 1 else (plural or word + "s")}'
