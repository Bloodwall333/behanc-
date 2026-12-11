"""Non-invasive BEHANC final stabilization layer.

No new polling, MTProto account, voice worker, codec, ffmpeg, task supervisor,
or render pipeline is created or patched here. Admin menus are not permission
boundaries: existing handlers remain authoritative at execution time.
"""
from __future__ import annotations
import logging
from telegram.ext import CommandHandler,CallbackQueryHandler
from .menus import MenuPublisher
from .ui_theme_v62779 import install_ui_theme
from .social import Social,KINDS

LOG=logging.getLogger('media_guard.final75')

class FinalCore:
    def __init__(self,app,service):
        self.app=app;self.s=service
        self.menus=MenuPublisher(app,service)
        self.social=Social(service)

    async def publish_commands(self):
        return await self.menus.publish_commands()


def install(app,service):
    install_ui_theme()  # MG79: native color buttons and conservative sentence casing
    if getattr(service,'final_core',None):
        raise RuntimeError('Final Core already installed: refusing double registration')
    core=FinalCore(app,service)
    service.final_core=core
    # The already-installed MultiGroup route guard executes in group -100.
    # These routes follow the guard but precede legacy /help in group 0.
    app.add_handler(CommandHandler('help',core.menus.help),group=-50)
    app.add_handler(CallbackQueryHandler(core.menus.help_callback,pattern=r'^bc75:h:\d{1,3}$'),group=-50)
    app.add_handler(CallbackQueryHandler(core.menus.help_callback,pattern=r'^home:help$'),group=-50)
    app.add_handler(CallbackQueryHandler(core.menus.help_callback,pattern=r'^mghelp:\d{1,3}$'),group=-50)
    app.add_handler(CommandHandler('beconfig',core.menus.owner_config),group=-49)
    app.add_handler(CommandHandler(list(KINDS),core.social.command),group=-49)
    app.add_handler(CallbackQueryHandler(core.social.callback,pattern=r'^bc75:s:(next|change)$'),group=-49)
    LOG.info('BEHANC final core v6.27.75 registered | command scopes=role-based | voice=unchanged')
    return core
