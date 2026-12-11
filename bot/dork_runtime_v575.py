"""MediaGuard V5.7.5 additive adapter: keyless-only indexes, original Telegraph card.

The V5.7.4 Research Desk stays installed. Only its registered /dork-related
callbacks are replaced at startup, no existing source or PTB unrelated handler
is modified or removed.
"""
from __future__ import annotations

from . import dork_runtime_v573 as legacy
from .dork_sources_v575 import KeylessResearchEngine, configured_searxng


HELP = ('<b>MediaGuard · Research desk</b>\n\n'
        '<b>Public research, without search API keys</b>\n'
        '<code>/dork deep all fbi archives</code>  Broad multi-index search\n'
        '<code>/dork code telegram bot</code>  Public GitHub repositories\n'
        '<code>/dork datasets climate change</code>  Public datasets and archives\n'
        '<code>/dork books ancient philosophy</code>  Open Library\n'
        '<code>/dork scholar neuroscience</code>  Scientific publications\n'
        '<code>/dork docs government report</code>  Public PDFs and documents\n'
        '<code>/dork news technology</code>  Recent indexed headlines\n'
        '<code>/dork archives historical records</code>  Internet Archive\n\n'
        '<b>Other commands</b>\n'
        '<code>/dorksources</code>  Free source catalogue\n'
        '<code>/dorkstatus</code>  Local configuration\n'
        '<code>/dorkoperators</code>  Query refinement guide\n'
        '<code>/dorkcover status</code>  Telegraph cover settings\n\n'
        '<i>Telegraph cover, full report and paginated Telegram results are retained. '
        'Available results depend on the public indexes.</i>')

SOURCES = ('<b>Research desk · Public indexes</b>\n\n'
           '<b>Open indexes / no API key</b>\n'
           'Bing RSS · Google public results (best effort) · DuckDuckGo\n'
           'Google News RSS · Wikipedia · Internet Archive\n'
           'Crossref · Europe PMC · OpenAlex · arXiv\n'
           'GitHub public repositories · Open Library\n\n'
           '<b>Optional self-hosted instance</b>\n'
           'SearXNG: ' + ('Enabled' if configured_searxng() else 'Disabled') + '\n\n'
           '<i>GitHub anonymous search is rate-limited. HTML search can fail or deny access. '
           'No bypass, credential access, paid plans or fabricated results.</i>')

OPERATORS = ('<b>Research desk · Search operators</b>\n\n'
             '<code>"exact phrase"</code>  Look for a phrase\n'
             '<code>site:example.org term</code>  Narrow to a public site\n'
             '<code>filetype:pdf term</code>  Find indexed PDF documents\n'
             '<code>intitle:report term</code>  Request title matching (where supported)\n'
             '<code>term -unwanted</code>  Exclude a word (where supported)\n\n'
             '<b>Examples</b>\n'
             '<code>/dork deep docs site:who.int health report</code>\n'
             '<code>/dork deep code python telegram</code>\n'
             '<code>/dork deep scholar material science</code>\n\n'
             '<i>Operators are interpreted by each source. Some public indexes '
             'ignore unsupported search syntax.</i>')


class ResearchDesk575(legacy.ResearchDesk):
    def __init__(self, original_handlers):
        super().__init__(original_handlers)
        self.engine = KeylessResearchEngine(self.s.web)
        from .dork_runtime_v572 import SearchFacade
        self.covers = SearchFacade(self.engine)

    async def dork_command(self,update,context):
        args=list(context.args or [])
        if len(args)==1 and args[0].lower() in ('help','sources','status','operators'):
            match=args[0].lower()
            if match=='help':
                return await self.dorkhelp_command(update,context)
            if match=='sources':
                return await self.dorksources_command(update,context)
            if match=='operators':
                return await self.dorkoperators_command(update,context)
            return await self.dorkstatus_command(update,context)
        return await super().dork_command(update,context)

    async def dorkhelp_command(self,update,context):
        from .handlers import safe_reply
        return await safe_reply(update.effective_message,HELP,parse_mode='HTML')

    async def dorksources_command(self,update,context):
        from .handlers import safe_reply
        return await safe_reply(update.effective_message,SOURCES,parse_mode='HTML')

    async def dorkoperators_command(self,update,context):
        from .handlers import safe_reply
        return await safe_reply(update.effective_message,OPERATORS,parse_mode='HTML')

    async def dorkstatus_command(self,update,context):
        from .handlers import safe_reply
        chat=update.effective_chat
        cover=self.covers.cover_url_for(chat.id) if chat and chat.type in ('group','supergroup') else None
        return await safe_reply(update.effective_message,
            '<b>MediaGuard · Research desk</b>\n\n'
            '<b>Search:</b> Multi-index public research\n'
            '<b>Delivery:</b> Telegraph cover + complete report + Telegram pages\n'
            '<b>Public search keys:</b> Not required\n'
            f'<b>SearXNG:</b> {"Configured" if configured_searxng() else "Disabled"}\n'
            f'<b>Cover:</b> {"Public HTTPS URL configured" if cover else "Optional / not configured"}\n'
            f'<b>Active cached reports:</b> {len(self.cache)}\n\n'
            '<i>GitHub and other public sources are rate-limited. Real connectivity '
            'is evaluated during each research request.</i>',parse_mode='HTML')


def _update_catalogue():
    from . import command_directory as directory
    Entry=directory.Entry
    wanted=(
      Entry('dork','/dork [deep] [mode] topic','Public, keyless, multi-index research with Telegraph preview.'),
      Entry('dorkhelp','/dorkhelp','Research modes and examples.'),
      Entry('dorksources','/dorksources','Public free source catalogue.'),
      Entry('dorkstatus','/dorkstatus','Research configuration and cover.'),
      Entry('dorkoperators','/dorkoperators','Search operators and refinement examples.'),
      Entry('dorkcover','/dorkcover status | url HTTPS_IMAGE_URL | reset',
            'Set the Telegraph preview cover (group admins only).',True),
    )
    remove={entry.name for entry in wanted}
    catalogue=[]
    for category,entries in directory.CATALOG:
        remainder=tuple(entry for entry in entries if entry.name not in remove)
        if remainder:
            catalogue.append((category,remainder))
    catalogue.append(('Research desk',wanted))
    directory.CATALOG=tuple(catalogue)
    from . import handlers
    commands={x[0] for x in handlers.COMMON}
    updates={'dork':'Search public indexes with a Telegraph report',
             'dorkhelp':'Research modes and examples',
             'dorksources':'Explore free public search indexes',
             'dorkstatus':'Research and cover status',
             'dorkoperators':'Search operators and syntax'}
    for i,(name,description) in enumerate(handlers.COMMON):
        if name in updates:
            handlers.COMMON[i]=(name,updates[name])
    for name,description in updates.items():
        if name not in commands:
            handlers.COMMON.append((name,description))


def install(app,handlers):
    from telegram.ext import CommandHandler, CallbackQueryHandler
    from .handlers import protected
    group=app.handlers.get(0)
    if not isinstance(group,list):
        raise RuntimeError('Telegram handler group 0 missing.')
    methods={'dork':'dork_command','dorkhelp':'dorkhelp_command',
             'dorksources':'dorksources_command','dorkstatus':'dorkstatus_command',
             'dorkoperators':'dorkoperators_command'}
    mapping={}
    callback_indexes=[]
    for index,handler in enumerate(group):
        if isinstance(handler,CommandHandler):
            found=set(handler.commands)&set(methods)
            if found:
                if len(found)!=1 or len(handler.commands)!=1 or next(iter(found)) in mapping:
                    raise RuntimeError('Ambiguous research command registration, refusing to modify.')
                mapping[next(iter(found))]=index
        elif isinstance(handler,CallbackQueryHandler):
            pattern=getattr(handler,'pattern',None)
            value=getattr(pattern,'pattern',pattern)
            if isinstance(value,str) and (value.startswith('^d573:') or value.startswith('d573:')):
                callback_indexes.append(index)
    if not {'dork','dorkhelp','dorksources','dorkstatus'} <= set(mapping):
        raise RuntimeError('V5.7.4 research commands not registered. Install V5.7.4 first.')
    if len(callback_indexes)!=1:
        raise RuntimeError('Expected exactly one original research page callback. No changes made.')
    desk=ResearchDesk575(handlers)
    staged={name:CommandHandler(name,protected(getattr(ResearchDesk575,method)).__get__(desk,ResearchDesk575))
            for name,method in methods.items()}
    pages=CallbackQueryHandler(protected(ResearchDesk575.page_callback).__get__(desk,ResearchDesk575),
                               pattern=r'^d573:[a-f0-9]{10}:[0-9]{1,2}$')
    # Validate catalogue update before modifying handlers, and rollback it if needed.
    from . import command_directory
    from . import handlers as handler_module
    original_catalog=command_directory.CATALOG
    original_common=list(handler_module.COMMON)
    try:
        _update_catalogue()
        for name,index in mapping.items():
            group[index]=staged[name]
        for name in methods:
            if name not in mapping:
                group.append(staged[name])
        group[callback_indexes[0]]=pages
    except BaseException:
        command_directory.CATALOG=original_catalog
        handler_module.COMMON[:]=original_common
        raise
    return desk
