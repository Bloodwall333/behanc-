"""Post-v62714 compatibility hooks, without replacing business modules."""
from __future__ import annotations
import asyncio
import html
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from . import ocr

LOG=logging.getLogger('media_guard.repair62715')
URL_PATTERN=re.compile(r'https://telegra\.ph/[A-Za-z0-9_-]+')


def _repair_loaded_spool_classes():
    """Repair already-imported plugin spool classes, including external modules."""
    adjusted=[]
    for name,module in list(sys.modules.items()):
        if module is None:continue
        klass=getattr(module,'ScreenSpoolSession',None)
        if isinstance(klass,type) and not hasattr(klass,'announced_total'):
            try:
                setattr(klass,'announced_total',0)
                adjusted.append(name)
            except (AttributeError,TypeError):
                pass
    if adjusted:
        LOG.info('MG62715 SCREEN | repaired loaded spool class in %s',', '.join(adjusted[:8]))
    return adjusted


def _attach_screen(service):
    _repair_loaded_spool_classes()
    for candidate in (getattr(service,'screen_links',None),getattr(service,'links',None)):
        if candidate is None:continue
        klass=type(candidate)
        stream=getattr(klass,'screen_sources',None)
        if stream is None or getattr(stream,'_mg_spool_repair_62715',False):continue
        import inspect
        if not inspect.isasyncgenfunction(stream):continue
        async def repaired(self,*args,__source=stream,**kwargs):
            _repair_loaded_spool_classes()
            async for item in __source(self,*args,**kwargs):
                _repair_loaded_spool_classes()
                yield item
        repaired._mg_spool_repair_62715=True
        klass.screen_sources=repaired
        LOG.info('MG62715 SCREEN | spool class resolution guard installed')


def _attach_ocr():
    from ..clean_suite_v62714 import ocr as prev
    prev.extract_reply_text=ocr.extract_reply_text
    try:
        from ..trs_v6277 import runtime as trs
        trs.extract_reply_text=ocr.extract_reply_text
    except ImportError:
        LOG.warning('MG62715 OCR | TRS module unavailable; skipping translation hook')
    LOG.info('MG62715 OCR | sticker WEBM frame fallback active')


def _attach_panel(service,handlers):
    mgr=getattr(service,'_mg_panel_cover_manager',None)
    if mgr is None:
        LOG.warning('MG62715 PANEL | v62714 manager unavailable')
        return
    local=Path(service.config.data_dir)/'panel_telegraph_covers_v62715'
    local.mkdir(parents=True,exist_ok=True)
    publish_lock=asyncio.Lock()

    def page_path(chat_id):
        return local / (str(int(chat_id))+'.json')

    def get_page(chat_id):
        try:
            obj=json.loads(page_path(chat_id).read_text('utf8'))
            cover=mgr.get(chat_id)
            if obj.get('cover')==cover and isinstance(obj.get('url'),str) and URL_PATTERN.fullmatch(obj['url']):
                return obj['url']
        except (OSError,ValueError,TypeError):
            pass
        return ''

    async def publish(chat_id):
        url=mgr.get(chat_id)
        if not url:return ''
        old=get_page(chat_id)
        if old:return old
        async with publish_lock:
            old=get_page(chat_id)
            if old:return old
            publisher=getattr(getattr(service,'xp',None),'publisher',None)
            if publisher is None:return ''
            # This content is a cover/legend only, not a stale copy of live settings.
            nodes=[{'tag':'figure','children':[{'tag':'img','attrs':{'src':url}}]},
                   {'tag':'h3','children':['MediaGuard • Control Center']},
                   {'tag':'p','children':['Painel de administração do grupo. As configurações e os botões ativos estão na conversa privada do bot.']}]
            try:
                link=await publisher.publish(int(chat_id),0,'control_center_cover_v62715',
                                           'MediaGuard • Control Center',nodes)
            except Exception as exc:
                LOG.warning('MG62715 PANEL | Telegraph publication unavailable: %s',type(exc).__name__)
                return ''
            if not isinstance(link,str) or not URL_PATTERN.fullmatch(link):return ''
            tmp=page_path(chat_id).with_suffix('.tmp')
            tmp.write_text(json.dumps({'url':link,'cover':url},ensure_ascii=False),encoding='utf8')
            os.replace(tmp,page_path(chat_id))
            return link

    original_set=mgr.set
    async def set_with_publication(chat_id,raw):
        await original_set(chat_id,raw)
        await publish(chat_id)  # page is updated during the same command when Telegraph allows it

    original_remove=mgr.remove
    def remove_and_forget(chat_id):
        original_remove(chat_id)
        page_path(chat_id).unlink(missing_ok=True)

    mgr.set=set_with_publication
    mgr.remove=remove_and_forget

    # The original Control Center is a different publisher from XP and uses
    # its own Telegraph preview URL. Replace ONLY that single preview URL with
    # a cover-bearing Telegraph page; native buttons and status remain intact.
    original_content=handlers.content_panel
    async def content_panel(*args,**kwargs):
        # MG_PANEL_BINDING_FIX_62716: preserve descriptor binding semantics
        text,markup=await original_content(*args,**kwargs)
        cfg=kwargs.get('cfg',args[-1] if args else None)
        chat_id=cfg.get('chat_id') if hasattr(cfg,'get') else None
        if chat_id is None or not mgr.get(chat_id):return text,markup
        link=await publish(chat_id)
        if not link:return text,markup
        if URL_PATTERN.search(text):
            text=URL_PATTERN.sub(lambda m: link,text,count=1)
        else:
            text+='\n\n<a href="'+html.escape(link,quote=True)+'">Telegraph • Control Center</a>'
        return text,markup
    handlers.content_panel=content_panel
    LOG.info('MG62715 PANEL | Control Center Telegraph cover routing active')


def install(app,service,handlers):
    if getattr(service,'_mg_repair_62715',False):return
    _attach_screen(service)
    _attach_ocr()
    _attach_panel(service,handlers)
    service._mg_repair_62715=True
    LOG.info('MG62715 | OCR + panel compatibility hooks installed')
