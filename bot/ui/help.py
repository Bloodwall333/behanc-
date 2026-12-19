"""The single /help message, built from the command table (bot/ui/commands.py)."""
from __future__ import annotations

from html import escape

from .commands import CATEGORIES, visible

_TITLES = {
    'General': 'General', 'Voice': 'Voice chat', 'Media': 'Media', 'Stats': 'Stats and profiles',
    'Fun': 'Fun', 'Games': 'Games', 'Mod': 'Moderation and settings', 'Feeds': 'Feeds',
    'Covers': 'Covers', 'Owner': 'Owner',
}


def help_text(*, admin: bool = False, owner: bool = False, available=None) -> str:
    rows = visible(admin=admin, owner=owner, available=available)
    groups = sum(1 for cat in CATEGORIES if any(c.category == cat for c in rows))
    out = ['<b>Behanc</b>', f'You can use {len(rows)} commands in {groups} sections.', 'Tap one or type it.']
    for cat in CATEGORIES:
        part = [c for c in rows if c.category == cat]
        if not part:
            continue
        out.append('')
        out.append(f'<b>{escape(_TITLES.get(cat, cat))}</b>')
        out.extend(f'/{c.name} — {escape(c.description)}' for c in part)
    return '\n'.join(out)
