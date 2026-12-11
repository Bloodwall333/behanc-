"""Public Portuguese command reference on Telegraph. Minimal Telegram response.

The normal `/help` flow publishes (or edits) a page; only an authenticated group
administrator can configure /tcover. Uses the existing XP Telegraph account and
rate-limit/backoff, so the voice engine is never blocked by new dependencies.
"""
from __future__ import annotations
import asyncio
import html
import json
import os
import tempfile
from pathlib import Path
from telegram import LinkPreviewOptions
from telegram.error import BadRequest
from .command_directory import catalog_groups
from .xp.telegraph_manager import node, cover_node
from .xp.xp_cover_manager import verify_cover

CAT_LABELS = {category: category.title() for category in (
    'ESSENTIALS', 'MUSIC & VOICE', 'VIDEO & SCREEN', 'PVP ARENA',
    'PARTY & GAMES', 'MODERATION', 'PUBLICATIONS', 'OSINT & NEWS RESEARCH',
    'ADDITIONAL COMMANDS')}


class HelpTelegraph:
    def __init__(self, service):
        self.s=service
        self.lock=asyncio.Lock()

    def _file(self,chat_id):
        return Path(self.s.config.data_dir)/'help_telegraph'/f'{int(chat_id)}.json'

    def _load(self,chat_id):
        path=self._file(chat_id)
        if not path.is_file():return ''
        try:
            data=json.loads(path.read_text('utf8'))
            return data.get('url','') if isinstance(data,dict) else ''
        except (ValueError,OSError):return ''

    def cover(self,chat_id):
        return self._load(chat_id) or self._load(0)

    async def change_cover(self,chat_id,arg):
        if arg in ('off','remove','clear'):
            path=self._file(chat_id)
            path.unlink(missing_ok=True)
            return False
        url=await verify_cover(self.s,arg)
        path=self._file(chat_id)
        path.parent.mkdir(parents=True,exist_ok=True)
        fd,temp=tempfile.mkstemp(dir=path.parent,prefix='.help-cover-')
        try:
            with os.fdopen(fd,'w',encoding='utf8') as out:
                json.dump({'url':url},out,ensure_ascii=False)
                out.flush();os.fsync(out.fileno())
            os.replace(temp,path)
        finally:
            if os.path.exists(temp):os.unlink(temp)
        return True

    def _nodes(self,application,chat_id):
        nodes=[]
        cover=self.cover(chat_id)
        if cover:nodes.append(cover_node(cover))
        groups=catalog_groups(application)
        nodes.extend([node('h3','Command Directory'),
                      node('p','MediaGuard · operational commands and permissions.'),
                      node('p','Commands depend on group permissions. External services may be unavailable.')])
        for cat,entries in groups:
            nodes.append(node('h4',CAT_LABELS.get(cat, cat.title())))
            for entry in entries:
                description=entry.detail or 'Use the module-specific help for this command.'
                usage=entry.usage if entry.name not in ('help','profile') else ('/help' if entry.name=='help' else '/im')
                nodes.append(node('p',node('strong',usage),
                         ' · '+description+ (' (admin)' if entry.admin else '')))
        nodes.append(node('hr'))
        nodes.append(node('p','The bot tracks observed group activity only. Historical messages from before installation are not available.'))
        return nodes

    async def page(self,application,chat_id):
        key=chat_id if chat_id<0 else 0
        content=self._nodes(application,key)
        # Publisher persists one page per group and edits it when configuration changes.
        existing=await self.s.xp.db.get_page(key,0,'help_v6113')
        try:
            return await self.s.xp.publisher.publish(key,0,'help_v6113',
                'MediaGuard · Command Directory',content)
        except Exception:
            if existing and existing.get('url'):
                return existing['url']
            raise

    async def send_link(self,message,application,chat_id):
        async with self.lock:
            url=await self.page(application,chat_id)
        link='<a href="'+html.escape(url,quote=True)+'">Commands</a>'
        opts=LinkPreviewOptions(is_disabled=False,prefer_large_media=True,show_above_text=True)
        try:
            return await message.reply_text(link,parse_mode='HTML',link_preview_options=opts,do_quote=False)
        except BadRequest as exc:
            if 'preview' not in str(exc).lower():raise
            return await message.reply_text(link,parse_mode='HTML',do_quote=False)
