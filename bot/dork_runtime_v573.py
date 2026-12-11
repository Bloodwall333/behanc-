"""MediaGuard 5.7.4 Telegraph research desk, isolated PTB adapter and paged result cache."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import secrets
import time
from urllib.parse import urlsplit
from .dork_search_v573 import ResearchEngine, ResearchBundle, parse_request, grouped_sources
from .public_search_v572 import SearchFailure
from .dork_preview_v572 import preview_options as telegraph_preview_options

LOG = logging.getLogger('media_guard.dork.ui')
PAGE_SIZE = 5
CACHE_TTL = 30*60
CACHE_MAX = 70


def escape(value, limit=200):
    return html.escape(str(value or '')[:limit], quote=False)


def validated_report_url(report_url):
    if not report_url:
        return None
    parsed = urlsplit(report_url)
    if parsed.scheme != 'https' or parsed.hostname != 'telegra.ph' or not parsed.path.strip('/'):
        raise ValueError('Unexpected Telegraph URL.')
    return report_url


def report_preview_kwargs(report_url):
    """Control Telegram's native Telegraph card, with an explicit link in the text.

    The preview stays on every paginated edit; unrelated search links can never
    become the card target. The Telegram 22.8 API accepts LinkPreviewOptions.
    """
    if report_url:
        validated_report_url(report_url)
        return {'link_preview_options': telegraph_preview_options(report_url)}
    return {'disable_web_page_preview': True}


def render_page(bundle, page=0, report_url=None, *, publisher_error=None):
    """Native Telegraph preview + genuinely clickable, paginated in-chat sources."""
    if not isinstance(bundle, ResearchBundle):
        raise TypeError('ResearchBundle required')
    if report_url:
        # Validate URL without requiring Telegram libraries in offline rendering tests.
        validated_report_url(report_url)
    hits = bundle.hits
    count = len(hits)
    total = max(1,(count+PAGE_SIZE-1)//PAGE_SIZE)
    if page < 0 or page >= total:
        raise ValueError('Page outside result range')
    label = 'Deep search' if bundle.depth == 'deep' else ('Quick search' if bundle.depth == 'quick' else 'Public research')
    providers = len(grouped_sources(hits))
    body = []
    if report_url:
        # Telegram needs the real URL in the message for the large rich preview.
        # Keeping it on every page prevents the card disappearing on navigation.
        body.extend(['<b>MediaGuard</b>  <i>· Research desk</i>',
                     f'<b>Complete Telegraph report</b>\n{html.escape(report_url,quote=False)}'])
    else:
        body.append('<b>MediaGuard</b>  <i>· Research desk</i>')
    body += [f'<b>Search:</b> {escape(bundle.query,180)}',
             f'<i>{label} · {escape(bundle.mode.title(),30)} · {bundle.generated}</i>',
             f'<blockquote>{count} indexed references · {providers} source indexes · Page {page+1}/{total}</blockquote>']
    if not hits:
        body.append('<i>No public search matches were returned. Try more specific terms or a different mode.</i>')
    for i, hit in enumerate(hits[page*PAGE_SIZE:(page+1)*PAGE_SIZE],page*PAGE_SIZE+1):
        host = urlsplit(hit.url).hostname or 'External source'
        title = escape(hit.title,145)
        url = html.escape(hit.url,quote=True)
        desc = escape(hit.description,165)
        body.append(f'<b>{i:02d}.</b> <a href="{url}">{title}</a>\n'
                    f'<i>{escape(host,65)} · {escape(hit.provider,35)}</i>' +
                    (f'\n{desc}' if desc else ''))
    if page == 0 and bundle.failed:
        body.append(f'<i>Some indexes unavailable: {escape(", ".join(bundle.failed),135)}.</i>')
    if page == total-1:
        if report_url:
            body.append('<i>The report above contains the collected indexed references.</i>')
        elif publisher_error:
            body.append('<i>Telegraph report unavailable. The indexed links above remain accessible.</i>')
        body.append('<i>Indexed references are not independently verified facts.</i>')
    text='\n\n'.join(body)
    if len(text) > 3800:
        raise ValueError('Research page unexpectedly exceeds message budget')
    return text


async def edit_with_telegraph_card(editor, text, *, report_url, reply_markup=None):
    """Edit without sacrificing search results if the preview API is rejected.

    Telegram may reject preview settings for some links or older clients; the
    fallback retains an explicit Telegraph URL and requests native preview.
    Do not fall back for unrelated HTTP/HTML errors.
    """
    from telegram.error import BadRequest
    params = {'parse_mode': 'HTML', 'reply_markup': reply_markup}
    try:
        return await editor(text, **params, **report_preview_kwargs(report_url))
    except BadRequest as exc:
        err = str(exc).lower()
        if not report_url or not any(term in err for term in (
                'preview', 'link preview', 'url host', 'webpage', 'web page')):
            raise
        LOG.info('Native Telegraph preview options rejected: %s', type(exc).__name__)
        return await editor(text, **params, disable_web_page_preview=False)


def menu_text(kind):
    if kind == 'help':
        return ('<b>MediaGuard · Research desk</b>\n\n'
                '<b>Search commands</b>\n'
                '<code>/dork fbi archives</code>  Public web indexes\n'
                '<code>/dork deep fbi archives</code>  More queries and indexes\n'
                '<code>/dork docs investigation</code>  Public PDF and documents\n'
                '<code>/dork archives agency records</code>  Internet Archive\n'
                '<code>/dork scholar neuroscience</code>  Academic metadata\n'
                '<code>/dork news brazil economy</code>  Indexed headlines\n'
                '<code>/dork all topic</code>  Mixed indexes\n\n'
                '<b>Additional tools</b>\n'
                '/dorksources  Provider catalogue\n'
                '/dorkstatus  Configuration and availability\n'
                '/dorkcover status  Check group cover (admin)\n'
                '/dorkcover url HTTPS_IMAGE_URL  Set Telegraph cover (admin)\n\n''<i>Results appear alongside the Telegraph preview card and in the complete report.</i>\n''<i>Only public source indexes are queried.</i>')
    if kind == 'sources':
        google = 'Configured (legacy)' if os.environ.get('GOOGLE_CSE_API_KEY') and os.environ.get('GOOGLE_CSE_CX') else 'Not configured'
        brave = 'Configured' if os.environ.get('BRAVE_SEARCH_API_KEY') else 'Not configured'
        return ('<b>Research desk · Sources</b>\n\n'
                '<b>Keyless public indexes</b>\n'
                'Bing RSS · Google public results (best effort) · DuckDuckGo public HTML\n'
                'Google News RSS · Wikipedia · Internet Archive\n'
                'Crossref · Europe PMC\n\n'
                '<b>Optional indexed search APIs</b>\n'
                f'Brave Search: {brave}\n'
                f'Google Custom Search: {google}\n\n'
                '<i>Public HTML providers may block automated access. No CAPTCHA bypass or guaranteed Google access.</i>')
    raise ValueError('Unsupported menu')


class ResearchDesk:
    def __init__(self, original_handlers):
        self.original_handlers = original_handlers
        self.s = original_handlers.s
        if not getattr(self.s,'web',None):
            raise RuntimeError('MediaGuard public Web service unavailable')
        self.engine = ResearchEngine(self.s.web)
        # Existing V5.7.2 stores cover URLs separately, preserve same mechanism.
        from .dork_runtime_v572 import SearchFacade
        self.covers = SearchFacade(self.engine)
        self.cache = {}

    def _prune(self):
        now=time.monotonic()
        for key, item in list(self.cache.items()):
            if item[0] < now:
                del self.cache[key]
        if len(self.cache) >= CACHE_MAX:
            for key, _ in sorted(self.cache.items(),key=lambda kv: kv[1][0])[:len(self.cache)-CACHE_MAX+1]:
                del self.cache[key]

    def _save(self, chat_id, bundle, report_url, publisher_error):
        self._prune()
        code=secrets.token_hex(5)
        self.cache[code]=(time.monotonic()+CACHE_TTL,chat_id,bundle,report_url,publisher_error)
        return code

    @staticmethod
    def markup(code,page,total,report):
        from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
        nav=[]
        if page>0:
            nav.append(Button('‹ Previous',callback_data=f'd573:{code}:{page-1}'))
        nav.append(Button(f'{page+1} / {total}',callback_data=f'd573:{code}:{page}'))
        if page+1<total:
            nav.append(Button('Next ›',callback_data=f'd573:{code}:{page+1}'))
        rows=[nav]
        if report:
            rows.append([Button('Complete research report',url=report)])
        return Markup(rows)

    async def dork_command(self, update, context):
        from .handlers import safe_reply
        chat, message, user = update.effective_chat, update.effective_message, update.effective_user
        if not chat or not message or not user or chat.type not in ('group','supergroup'):
            raise ValueError('Use /dork inside a Telegram group.')
        parts=list(context.args or [])
        if len(parts)==1 and parts[0].lower() in ('help','sources','status'):
            if parts[0].lower()=='status':
                return await self.dorkstatus_command(update,context)
            return await safe_reply(message,menu_text('help' if parts[0].lower()=='help' else 'sources'),parse_mode='HTML')
        query, mode, depth = parse_request(parts)
        if not self.s.gate.allow(('d573_user',user.id),2,90):
            raise ValueError('Research rate limit: two searches per 90 seconds.')
        if not self.s.gate.allow(('d573_chat',chat.id),6,120):
            raise ValueError('Group research rate limit reached. Try again later.')
        status=await safe_reply(message,f'<b>Research desk</b>\n<i>Scanning public indexes for</i> {escape(query,150)}…',parse_mode='HTML')
        async def perform():
            try:
                bundle=await asyncio.wait_for(self.engine.research(query,mode,depth),timeout=78)
                report=None
                report_error=None
                if bundle.hits:
                    try:
                        cover=self.covers.cover_url_for(chat.id)
                        # Default to a valid saved HTTPS cover. Failure of local upload is harmless.
                        if not cover and os.getenv('DORK_IMAGE_UPLOAD','1')=='1':
                            cover=await asyncio.wait_for(self.engine._upload_cover(self.engine.cover_file_for(chat.id)),timeout=11)
                        report=await asyncio.wait_for(self.engine.publish_bundle(bundle,cover),timeout=26)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        report_error=type(exc).__name__
                        LOG.info('Telegraph publishing unavailable: %s',type(exc).__name__)
                code=self._save(chat.id,bundle,report,report_error)
                total=max(1,(len(bundle.hits)+PAGE_SIZE-1)//PAGE_SIZE)
                await edit_with_telegraph_card(
                    status.edit_text, render_page(bundle,0,report,publisher_error=report_error),
                    report_url=report, reply_markup=self.markup(code,0,total,report))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                ref=await self.s.errors.record('research_d573',exc,chat.id)
                try:
                    await status.edit_text(f'<b>Research desk</b>\nSearch unavailable. Reference: <code>{escape(ref,50)}</code>',parse_mode='HTML')
                except Exception:
                    LOG.warning('Unable to update failed research status')
        context.application.create_task(perform(),name=f'd573_{chat.id}_{message.message_id}')

    async def dorkhelp_command(self,update,context):
        from .handlers import safe_reply
        return await safe_reply(update.effective_message,menu_text('help'),parse_mode='HTML')

    async def dorksources_command(self,update,context):
        from .handlers import safe_reply
        return await safe_reply(update.effective_message,menu_text('sources'),parse_mode='HTML')

    async def dorkstatus_command(self,update,context):
        from .handlers import safe_reply
        chat=update.effective_chat
        is_group=chat and chat.type in ('group','supergroup')
        cover=self.covers.cover_url_for(chat.id) if is_group else None
        config=(f'Cover: {"Public HTTPS URL configured" if cover else "None (optional)"}')
        return await safe_reply(update.effective_message,
            '<b>Research desk · Status</b>\n\n'
            'Engine: Multi-index public research\n'
            'Delivery: Telegraph preview + paginated Telegram results\n'
            'Telegraph: Featured report, best effort\n'
            f'{config}\n'
            f'Brave API: {"Configured" if os.getenv("BRAVE_SEARCH_API_KEY") else "Not configured"}\n'
            f'Google Custom Search: {"Configured" if os.getenv("GOOGLE_CSE_API_KEY") and os.getenv("GOOGLE_CSE_CX") else "Not configured"}\n'
            f'Cached reports: {len(self.cache)}\n\n'
            '<i>Live provider connectivity is checked during searches.</i>', parse_mode='HTML')

    async def page_callback(self,update,context):
        q=update.callback_query
        if not q or not q.message:
            return
        import re
        match=re.fullmatch(r'd573:([a-f0-9]{10}):([0-9]{1,2})',q.data or '')
        if not match:
            return await q.answer('Invalid research page.',show_alert=True)
        code,page=match[1],int(match[2])
        self._prune()
        cached=self.cache.get(code)
        if not cached or cached[1]!=q.message.chat_id:
            return await q.answer('This research session has expired.',show_alert=True)
        _,_,bundle,report,error=cached
        total=max(1,(len(bundle.hits)+PAGE_SIZE-1)//PAGE_SIZE)
        if page>=total:
            return await q.answer('Page is not available.',show_alert=True)
        await q.answer()
        from telegram.error import BadRequest
        try:
            await edit_with_telegraph_card(
                q.edit_message_text, render_page(bundle,page,report,publisher_error=error),
                report_url=report, reply_markup=self.markup(code,page,total,report))
        except BadRequest as exc:
            if 'not modified' not in str(exc).lower():
                raise


def register_help_catalogue():
    """Replace only public research entries in live command catalogue."""
    from . import command_directory as directory
    Entry=directory.Entry
    wanted=(
        Entry('dork','/dork [deep] [mode] search terms',
              'Public research with a Telegraph cover preview, complete report and paginated Telegram links.'),
        Entry('dorkhelp','/dorkhelp','Search modes, deep research and practical examples.'),
        Entry('dorksources','/dorksources','List public research providers and optional API integrations.'),
        Entry('dorkstatus','/dorkstatus','Research configuration, cover state and report availability.'),
        Entry('dorkcover','/dorkcover status | url HTTPS_IMAGE_URL | reset',
              'Set the Telegraph cover image for rich previews (group admins only).',True),
    )
    catalogue=[]
    for category,entries in directory.CATALOG:
        fresh=tuple(entry for entry in entries if entry.name not in {x.name for x in wanted})
        if fresh:
            catalogue.append((category,fresh))
    catalogue.append(('Research desk',wanted))
    directory.CATALOG=tuple(catalogue)


def register_bot_menu():
    """Add new commands to existing BotCommand menu; never clobber group admin commands."""
    from . import handlers as module
    existing={x[0] for x in module.COMMON}
    for item in (
        ('dork','Research public web sources and indexed documents'),
        ('dorkhelp','Research command modes and examples'),
        ('dorksources','See research sources and optional APIs'),
        ('dorkstatus','Check the public research engine'),
    ):
        if item[0] not in existing:
            module.COMMON.append(item)
    if not any(x[0]=='dorkcover' for x in module.ADMIN):
        module.ADMIN.append(('dorkcover','Configure the optional research report cover'))


def install(app,handlers):
    from telegram.ext import CommandHandler, CallbackQueryHandler
    from .handlers import protected
    group=app.handlers.get(0)
    if not isinstance(group,list):
        raise RuntimeError('Telegram default handler group missing')
    desk=ResearchDesk(handlers)
    commands=(('dork',ResearchDesk.dork_command),('dorkhelp',ResearchDesk.dorkhelp_command),
              ('dorksources',ResearchDesk.dorksources_command),('dorkstatus',ResearchDesk.dorkstatus_command))
    mapping={}
    for index,existing in enumerate(group):
        if not isinstance(existing,CommandHandler):
            continue
        intersection=set(existing.commands)&{x[0] for x in commands}
        if intersection:
            if len(existing.commands)!=1 or any(name in mapping for name in intersection):
                raise RuntimeError('Ambiguous research command registration')
            mapping[next(iter(intersection))]=index
    # Stage registration before committing. Existing /screen, media and arena unchanged.
    new={name:CommandHandler(name,protected(method).__get__(desk,ResearchDesk)) for name,method in commands}
    for name,index in mapping.items():
        group[index]=new[name]
    for name,_ in commands:
        if name not in mapping:
            group.append(new[name])
    app.add_handler(CallbackQueryHandler(protected(ResearchDesk.page_callback).__get__(desk,ResearchDesk),
                                         pattern=r'^d573:[a-f0-9]{10}:[0-9]{1,2}$'))
    register_help_catalogue()
    register_bot_menu()
    return desk
