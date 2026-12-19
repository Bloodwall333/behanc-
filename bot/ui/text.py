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


# --- Reply templates (docs: redesign TEXT_STYLE.md) -------------------------
# Plain sentences, numbers first, blocks split by one blank line, '— ' bullets,
# a closing next-step line. Every template returns HTML (Raw).

def span(seconds: Any) -> str:
    """17h 55m / 5m 12s / 40s."""
    try:
        s = max(0, int(seconds))
    except (TypeError, ValueError):
        return ''
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f'{d}d {h}h' if h else f'{d}d'
    if h:
        return f'{h}h {m}m' if m else f'{h}h'
    if m:
        return f'{m}m {s}s' if s and m < 10 else f'{m}m'
    return f'{s}s'


def num(n: Any) -> str:
    try:
        return f'{int(n):,}'
    except (TypeError, ValueError):
        return esc(n)


def blocks(*parts: Any) -> Raw:
    """Join non-empty blocks with one blank line."""
    return Raw('\n\n'.join(esc(p) for p in parts if p not in (None, '')))


def lines(*parts: Any) -> Raw:
    return Raw('\n'.join(esc(p) for p in parts if p not in (None, '')))


def bullets(lead: Any, items: Iterable[Any]) -> Raw:
    items = [esc(i) for i in items if i not in (None, '')]
    if not items:
        return Raw('')
    return Raw('\n'.join([esc(lead).rstrip(':') + ':', *('— ' + i for i in items)]))


def track(title: Any, artist: Any = None) -> Raw:
    t = f'"{esc(title or "Unknown track")}"'
    a = str(artist or '').strip()
    return Raw(t + (f' by {esc(a)}' if a and a.lower() not in ('unknown', 'youtube', 'soundcloud') else ''))


def queued(title: Any, artist: Any = None, *, position: int | None = None, eta: Any = None,
           requester: Any = None, length: Any = None) -> Raw:
    if position is not None and int(position) <= 0:
        head = f'Now playing {track(title, artist)}.'
        where = None
    else:
        head = f'Added {track(title, artist)} to the queue.'
        where = None
        if position:
            where = f'It is number {int(position)}' + (f' and starts in about {span(eta)}.' if eta else '.')
    meta = line(f'Requested by {requester}' if requester else None, dur(length) if length else None)
    return blocks(lines(Raw(head), where), meta)


def now_playing(title: Any, artist: Any = None, *, length: Any = None, requester: Any = None,
                up_next: Any = None) -> Raw:
    head = f'Now playing {track(title, artist)}' + (f', {dur(length)} long.' if length else '.')
    return blocks(Raw(head), f'Requested by {requester}.' if requester else None,
                  f'Up next: {up_next}.' if up_next else None)


def skipped(title: Any, next_title: Any = None, next_artist: Any = None, next_length: Any = None) -> Raw:
    head = f'Skipped {track(title)}.' if title else 'Skipped the current track.'
    nxt = (Raw(f'Now playing {track(next_title, next_artist)}' + (f', {dur(next_length)} long.' if next_length else '.'))
           if next_title else 'The queue is empty now.')
    return lines(Raw(head), nxt)


def queue_text(current: Any, items: Iterable[tuple[Any, Any]], *, total: Any = None) -> Raw:
    """current: (title, artist) or None; items: [(title, artist_or_meta), ...]."""
    items = list(items)
    if not current and not items:
        return blocks('The queue is empty.', 'Add a track with /play and a song name or link.')
    head = Raw(f'Now playing {track(*current)}.') if current else 'Nothing is playing right now.'
    if not items:
        return blocks(head, 'Nothing is waiting in the queue.')
    rows = [track(t, a) for t, a in items]
    more = f'{len(items)} waiting' + (f', {span(total)} in total.' if total else '.')
    return blocks(head, bullets('Up next', rows), more)


def stopped(cleared: int = 0) -> Raw:
    return blocks('Playback stopped.' + (f' {count(cleared, "track")} removed from the queue.' if cleared else ''),
                  'Start again with /play.')


def cooldown(seconds: Any, what: str = 'You already used this.') -> Raw:
    return lines(what, f'Next attempt in {span(seconds)}.')


def error(what: Any, hint: Any = None) -> Raw:
    """'That track could not be found.' + hint on its own line."""
    w = str(what).strip()
    w = w[:1].upper() + w[1:]
    if w and w[-1] not in '.!?':
        w += '.'
    h = str(hint or '').strip()
    if h:
        h = h[:1].upper() + h[1:]
        if h[-1] not in '.!?':
            h += '.'
    return lines(w, h or None)


def rep_given(target: Any, total: int, *, position: int | None = None, wait: Any = None) -> Raw:
    return blocks(Raw(f'You gave rep to {b(target)}. They now have {num(total)} rep.'),
                  f'Their position in the top is {position}.' if position else None,
                  f'Next rep in {span(wait)}.' if wait else None)


def coin(side: str, *, won: int | None = None, of: int | None = None) -> Raw:
    return lines(f'The coin landed on {side}.',
                 f'You have won {won} of your last {of} flips.' if won is not None and of else None)


def mod_action(name: Any, action: str, *, reason: Any = None, count_: str | None = None,
               duration: Any = None, nxt: Any = None) -> Raw:
    """'ana has been warned (2 of 3).' / 'Reason: links.' / next-step line."""
    head = f'{b(name)} has been {action}' + (f' for {duration}' if duration else '') + \
        (f' ({count_})' if count_ else '') + '.'
    return blocks(lines(Raw(head), f'Reason: {reason}.' if reason else None), nxt)


def unlocked(badge: str, detail: Any = None) -> Raw:
    return Raw(f'Achievement unlocked: {b(badge)}.' + (f' {esc(detail)}' if detail else ''))
