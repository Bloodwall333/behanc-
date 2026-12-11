"""MediaGuard V5.7.6: optional SearXNG availability, no changes outside /dork.

Replaces only research command/page callbacks already registered by V5.7.5.
Telegraph preview, cover, report renderer and existing pagination stay intact.
"""
from __future__ import annotations

from . import dork_runtime_v575 as previous
from .dork_searxng_v576 import OptionalSearxEngine, status_html


class ResearchDesk576(previous.ResearchDesk575):
    def __init__(self, original_handlers):
        super().__init__(original_handlers)
        self.engine = OptionalSearxEngine(self.s.web)
        from .dork_runtime_v572 import SearchFacade
        self.covers = SearchFacade(self.engine)

    async def dorkstatus_command(self, update, context):
        from .handlers import safe_reply
        chat = update.effective_chat
        group = chat and chat.type in ('group', 'supergroup')
        cover = self.covers.cover_url_for(chat.id) if group else None
        return await safe_reply(
            update.effective_message,
            '<b>MediaGuard · Research desk</b>\n\n'
            '<b>Search:</b> Multi-index public research\n'
            '<b>Delivery:</b> Telegraph cover + full report + Telegram pages\n'
            '<b>Search API keys:</b> Not required\n'
            '<b>SearXNG (optional):</b> ' + status_html(self.engine) + '\n'
            '<b>Last SearXNG check:</b> ' + self.engine.last_checked() + '\n'
            f'<b>Cover:</b> {"Public HTTPS URL configured" if cover else "Optional / not configured"}\n'
            f'<b>Active cached reports:</b> {len(self.cache)}\n\n'
            '<i>If SearXNG is rate-limited, forbidden or offline, the other public '
            'indexes and Telegraph report continue. The next eligible search '
            'checks SearXNG after cooldown; no API keys or background polling.</i>',
            parse_mode='HTML',
        )

    async def dorksources_command(self, update, context):
        from .handlers import safe_reply
        base = previous.SOURCES
        base = base.replace(
            '<b>Optional self-hosted instance</b>',
            '<b>Optional SearXNG (automatic fallback)</b>',
        )
        base += ('\n\n<b>Live SearXNG state:</b> ' + status_html(self.engine)
                 + '\n<i>HTTP 403 / 429 and timeouts pause only this index. '
                   'Other public indexes remain active.</i>')
        return await safe_reply(update.effective_message, base, parse_mode='HTML')


def install(app, handlers):
    """Atomic registration swap, leave every unrelated Telegram handler alone."""
    from telegram.ext import CommandHandler, CallbackQueryHandler
    from .handlers import protected
    group = app.handlers.get(0)
    if not isinstance(group, list):
        raise RuntimeError('Research group 0 is missing; no changes made.')
    methods = {'dork': 'dork_command', 'dorkhelp': 'dorkhelp_command',
               'dorksources': 'dorksources_command', 'dorkstatus': 'dorkstatus_command',
               'dorkoperators': 'dorkoperators_command'}
    registered = {}
    page_indexes = []
    for index, item in enumerate(group):
        if isinstance(item, CommandHandler):
            found = set(item.commands) & set(methods)
            if found:
                if len(found) != 1 or len(item.commands) != 1:
                    raise RuntimeError('Unexpected mixed research handler; no changes made.')
                name = next(iter(found))
                if name in registered:
                    raise RuntimeError('Duplicate research command; no changes made.')
                registered[name] = index
        elif isinstance(item, CallbackQueryHandler):
            pattern = getattr(item, 'pattern', None)
            raw = getattr(pattern, 'pattern', pattern)
            if isinstance(raw, str) and (raw.startswith('^d573:') or raw.startswith('d573:')):
                page_indexes.append(index)
    if set(registered) != set(methods) or len(page_indexes) != 1:
        raise RuntimeError('Expected complete V5.7.5 command handlers and one page handler. No changes made.')
    desk = ResearchDesk576(handlers)
    staged = list(group)
    for name, index in registered.items():
        callback = protected(getattr(ResearchDesk576, methods[name])).__get__(desk, ResearchDesk576)
        staged[index] = CommandHandler(name, callback)
    callback = protected(ResearchDesk576.page_callback).__get__(desk, ResearchDesk576)
    staged[page_indexes[0]] = CallbackQueryHandler(callback,
                              pattern=r'^d573:[a-f0-9]{10}:[0-9]{1,2}$')
    group[:] = staged
    return desk
