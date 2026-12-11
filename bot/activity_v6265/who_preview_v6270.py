"""Large-media Telegraph previews for /who; no original-command replies.

The Telegraph page owns the image and its figcaption. The group receives a
compact, lower-case text caption under the requested expanded link preview.
Telegram may ignore the enlargement preference if a preview is not eligible.
"""
from __future__ import annotations

from html import escape
from urllib.parse import urlsplit


def _clean(value, limit=85):
    return ''.join(c for c in str(value) if c.isprintable() and c not in '\r\n\t').strip()[:limit].lower()


def _valid_link(link):
    parsed = urlsplit(str(link))
    if parsed.scheme != 'https' or parsed.hostname != 'telegra.ph' or not parsed.path.startswith('/'):
        raise ValueError('The /who publisher returned an untrusted link')
    if parsed.username or parsed.password or parsed.port or parsed.fragment:
        raise ValueError('Invalid Telegraph address')
    return str(link)


def group_caption(*, link, ident, name, power, tier, chance, target_id, target_name):
    """HTML-escaped clean caption, entirely lower-case except numeric data."""
    link = _valid_link(link)
    pid = int(ident)
    if not 1 <= pid <= 2000:
        raise ValueError('Invalid Pokédex number')
    target_id = int(target_id)
    if target_id <= 0:
        raise ValueError('Invalid user id')
    value = _clean(name, 72) or 'pokémon'
    species = escape(value)
    tier_text = escape(_clean(tier, 32) or 'unknown')
    who = escape(_clean(target_name, 65) or 'member')
    actual_power = str(max(0, int(power))) if power is not None else 'unavailable'
    actual_chance = min(100, max(0, int(chance)))
    # The link is hidden in a clean call to action and explicitly used as the
    # preview URL; no raw telegra.ph/... slug pollutes the group.
    return (f'<b>{species} · #{pid:04d}</b>\n'
            f'power: {actual_power}  ·  rarity: {tier_text}\n'
            f'chance: {actual_chance}%  ·  trainer: <a href="tg://user?id={target_id}">{who}</a>\n'
            f'<a href="{escape(link, quote=True)}">view on telegraph</a>')


async def send_who_page(bot, *, chat_id, thread_id, link, ident, name,
                        power, tier, chance, target_id, target_name):
    """One independent Telegram message; do not resend on ambiguous errors."""
    from telegram import LinkPreviewOptions

    link = _valid_link(link)
    content = group_caption(link=link, ident=ident, name=name, power=power,
                            tier=tier, chance=chance, target_id=target_id,
                            target_name=target_name)
    options = {
        'chat_id': int(chat_id),
        'text': content,
        'parse_mode': 'HTML',
        'link_preview_options': LinkPreviewOptions(
            is_disabled=False,
            url=link,
            prefer_large_media=True,
            show_above_text=True,
        ),
        'connect_timeout': 8,
        'write_timeout': 15,
        'read_timeout': 20,
    }
    if thread_id is not None:
        options['message_thread_id'] = thread_id
    return await bot.send_message(**options)
