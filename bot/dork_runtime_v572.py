"""Safe V5.7.2 standalone sidecar for /dork and /dorkcover.

Does not modify the original Handlers implementation, PublicSearch module,
voice worker, sessions or database. Installed once during app construction.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import tempfile


def _safe_public_url(value):
    from .network_safety import public_https_url
    return bool(public_https_url(value)) and len(value) <= 1800


class SearchFacade:
    """Provide V5.7 cover and publication features using the bundled public search provider."""

    def __init__(self, original):
        self.original = original
        # Fail explicitly rather than switching to a different search backend.
        if not all(hasattr(original, key) for key in
                   ('account_file', 'cover_file_for', 'change_cover',
                    'remove_cover', '_upload_cover', 'publish', 'search', 'close')):
            raise RuntimeError('Public research service lacks the required V5.6 methods.')

    def __getattr__(self, key):
        return getattr(self.original, key)

    def _cover_url_file(self, chat_id):
        return Path(self.original.account_file).parent / 'dork_covers' / f'{int(chat_id)}.url'

    def cover_url_for(self, chat_id):
        path = self._cover_url_file(chat_id)
        if path.is_file() and not path.is_symlink():
            try:
                text = path.read_text('utf-8').strip()
                if _safe_public_url(text):
                    return text
            except (OSError, ValueError):
                pass
        value = os.environ.get('DORK_COVER_URL', '').strip()
        return value if _safe_public_url(value) else None

    def set_cover_url(self, chat_id, url):
        value = str(url).strip()
        if not _safe_public_url(value):
            raise ValueError('A public HTTPS image URL is required (max 1800 chars).')
        path = self._cover_url_file(chat_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        fd, temporary = tempfile.mkstemp(prefix='.cover-url-', dir=str(path.parent))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(value + '\n')
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return value

    async def change_cover(self, chat_id, telegram_photo):
        saved = await self.original.change_cover(chat_id, telegram_photo)
        self._cover_url_file(chat_id).unlink(missing_ok=True)
        return saved

    def remove_cover(self, chat_id):
        self.original.remove_cover(chat_id)
        self._cover_url_file(chat_id).unlink(missing_ok=True)

    async def publish(self, query, hits, source, cover_url=None, *, chat_id=None,
                      require_cover=False):
        from .public_search_v572 import SearchFailure
        if not hits:
            raise SearchFailure('No indexed public results to publish.')
        url = cover_url or self.cover_url_for(chat_id or 0)
        if url and not _safe_public_url(url):
            raise SearchFailure('The report cover must use a public HTTPS URL.')
        if not url and os.environ.get('DORK_IMAGE_UPLOAD', '1') == '1':
            url = await self.original._upload_cover(self.original.cover_file_for(chat_id or 0))
        if require_cover and (not url or not _safe_public_url(url)):
            raise SearchFailure('No publicly hosted cover available. Configure '
                '/dorkcover url https://example.com/cover.jpg. '
                'Telegraph image hosting may be unavailable.')
        return await self.original.publish(query, hits, source,
                                            cover_url=url, chat_id=chat_id)


class DorkOverride:
    def __init__(self, original_handlers):
        self.original_handlers = original_handlers
        self.s = original_handlers.s
        from .public_search_v572 import PublicSearch
        shared_web = getattr(self.s, "web", None)
        if shared_web is None:
            raise RuntimeError("MediaGuard Web service is not initialized.")
        self.dork = SearchFacade(PublicSearch(web=shared_web))

    async def dork_cover_command(self, update, context):
        from .handlers import safe_reply
        from .public_search_v572 import SearchFailure
        msg, chat = update.effective_message, update.effective_chat
        if not msg or not chat or chat.type not in ('group', 'supergroup'):
            raise ValueError('Use /dorkcover inside a group.')
        if not await self.original_handlers.is_admin(update):
            raise PermissionError('Only group administrators may update the report cover.')
        args = context.args or []
        action = args[0].lower() if args else ''
        if action == 'reset':
            self.dork.remove_cover(chat.id)
            return await safe_reply(msg, 'PUBLIC RESEARCH | COVER RESET\nThe default cover is selected.')
        if action == 'status':
            local = self.dork.cover_file_for(chat.id)
            url = self.dork.cover_url_for(chat.id)
            return await safe_reply(msg, 'PUBLIC RESEARCH | COVER\n'
                f'Local image: {local.name} ({"available" if local.is_file() else "missing"})\n'
                f'Public URL: {url or "not configured"}\n'
                'Public HTTPS hosting is recommended for Telegraph thumbnails.')
        if action == 'url':
            if len(args) != 2:
                raise ValueError('Usage: /dorkcover url https://example.com/cover.jpg')
            url = self.dork.set_cover_url(chat.id, args[1])
            return await safe_reply(msg, 'PUBLIC RESEARCH | COVER URL SAVED\n' + url)
        reply = msg.reply_to_message
        if not reply or not reply.photo:
            raise ValueError('Reply to a JPEG with /dorkcover, or use /dorkcover url HTTPS_URL.')
        try:
            await self.dork.change_cover(chat.id, reply.photo[-1])
        except SearchFailure as exc:
            raise ValueError(str(exc)) from exc
        return await safe_reply(msg, 'PUBLIC RESEARCH | COVER UPDATED\n'
            'Photo stored locally. Use a public HTTPS image URL if Telegraph '
            'does not accept uploads.')

    async def dork_command(self, update, context):
        from telegram.error import BadRequest, TelegramError
        from .public_search_v572 import parse_args, SearchFailure
        from .dork_preview_v572 import render_report, preview_options
        from .handlers import safe_reply
        message, chat, user = (update.effective_message, update.effective_chat,
                               update.effective_user)
        if not message or not chat or not user or chat.type not in ('group', 'supergroup'):
            raise ValueError('Use /dork inside a Telegram group.')
        query, mode = parse_args(context.args or [])
        if not self.s.gate.allow(('public_search_user', user.id), 2, 120):
            raise ValueError('Research limit: 2 searches per 2 minutes per user.')
        if not self.s.gate.allow(('public_search_group', chat.id), 5, 120):
            raise ValueError('Group search limit: wait before another report.')
        status = await safe_reply(message, 'MEDIA GUARD | PUBLIC RESEARCH\n'
            f'Query: {query[:100]}\nStatus: Searching public indexes...')

        async def perform():
            try:
                hits, provider = await asyncio.wait_for(self.dork.search(query, mode), timeout=100)
                await status.edit_text('PUBLIC RESEARCH | INDEXED\n'
                    f'Indexed links: {len(hits)}\nPublishing Telegraph report...')
                url = await asyncio.wait_for(self.dork.publish(
                    query, hits, provider, chat_id=chat.id, require_cover=True), timeout=40)
                announcement = render_report(query, len(hits), provider, url)
                try:
                    await status.edit_text(announcement, parse_mode='HTML',
                                           link_preview_options=preview_options(url))
                except BadRequest as exc:
                    await self.s.errors.record('dork_preview', exc, chat.id)
                    await status.edit_text(announcement, parse_mode='HTML',
                                           disable_web_page_preview=False)
            except asyncio.CancelledError:
                raise
            except (SearchFailure, asyncio.TimeoutError) as exc:
                try:
                    await status.edit_text('PUBLIC RESEARCH | NOT PUBLISHED\n'
                        f'Reason: {str(exc)[:260] or "Research timed out"}\n'
                        'No successful report has been claimed.')
                except TelegramError:
                    pass
            except Exception as exc:
                ref = await self.s.errors.record('dork_research', exc, chat.id)
                try:
                    await status.edit_text(f'PUBLIC RESEARCH | FAILED\nReference: {ref}')
                except TelegramError:
                    pass

        context.application.create_task(perform(),
            name=f'public_search_{chat.id}_{message.message_id}')


def _refresh_help_catalogue():
    """Describe both commands for the V5.5 paginated help without source edits."""
    try:
        from . import command_directory as directory
        from dataclasses import replace
        Entry = directory.Entry
        patched, registered = [], set()
        for category, entries in directory.CATALOG:
            updated = []
            for entry in entries:
                if entry.name == 'dork':
                    entry = replace(entry, usage='/dork [web|docs|reports|profiles|scholar|all] KEYWORD',
                        detail='Search public indexes and publish one Telegraph report with a link preview.')
                    registered.add('dork')
                elif entry.name == 'dorkcover':
                    entry = replace(entry,
                        usage='/dorkcover (reply to JPEG) | url HTTPS_IMAGE_URL | status | reset',
                        detail='Admins set the public cover displayed inside Telegraph reports.', admin=True)
                    registered.add('dorkcover')
                updated.append(entry)
            patched.append((category, tuple(updated)))
        missing = []
        if 'dork' not in registered:
            missing.append(Entry('dork', '/dork [mode] KEYWORD',
                'Search public web indexes and publish one Telegraph report.'))
        if 'dorkcover' not in registered:
            missing.append(Entry('dorkcover', '/dorkcover url HTTPS_IMAGE_URL | status | reset',
                'Manage the report cover (group administrators).', True))
        if missing:
            patched.append(('PUBLIC RESEARCH', tuple(missing)))
        directory.CATALOG = tuple(patched)
    except (ImportError, AttributeError, TypeError):
        pass


def install(app, handlers):
    """Register or replace only /dork and /dorkcover after main handlers install.

    Supports installations with or without the older V5.6 research module.
    No third-party sessions or other command handlers are changed.
    """
    from telegram.ext import CommandHandler
    from .handlers import protected
    group = app.handlers.get(0)
    if not isinstance(group, list):
        raise RuntimeError('PTB default command group not initialized.')
    locations = {}
    for index, handler in enumerate(group):
        if not isinstance(handler, CommandHandler):
            continue
        for command in ('dork', 'dorkcover'):
            if command in handler.commands:
                if command in locations or len(handler.commands) != 1:
                    raise RuntimeError(f'Ambiguous registration for /{command}.')
                locations[command] = index
    controller = DorkOverride(handlers)
    new_handlers = {}
    for command, func in [('dork', DorkOverride.dork_command),
                          ('dorkcover', DorkOverride.dork_cover_command)]:
        callback = protected(func).__get__(controller, DorkOverride)
        new_handlers[command] = CommandHandler(command, callback)
    # Transactional in-memory registration: do not modify before validation.
    for command, index in locations.items():
        group[index] = new_handlers[command]
    for command in ('dork', 'dorkcover'):
        if command not in locations:
            group.append(new_handlers[command])
    _refresh_help_catalogue()
