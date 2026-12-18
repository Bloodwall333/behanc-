"""q (reply): quote card, adapter onto bot.ui.renders.quote (see docs/DESIGN.md)."""
from __future__ import annotations


def _sanitize(text):
    raw = str(text or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    return ''.join(ch for ch in raw if ch == '\n' or ch == '\t' or ord(ch) >= 32)


def render_quote(text, author, username=None, avatar=None):
    body = _sanitize(text)
    if not body:
        raise ValueError('reply to a text message with q')
    if len(body) > 600:
        raise ValueError('quote too long; maximum 600 characters')
    from ..ui.renders import quote
    return quote(body, _sanitize(author).replace('\n', ' ').strip() or 'User', username, avatar)


quote_photo = render_quote
