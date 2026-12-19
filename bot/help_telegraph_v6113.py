"""/help as a Telegraph page built from the one command table (bot/ui/commands.py).

The page is cached per chat by the publisher's content fingerprint: it is only
republished when the table, the registered commands or the cover change.
The chat reply is a short line, a preview (instant view) and an "open" button.
"""
from __future__ import annotations
import asyncio
import html
import json
import os
import tempfile
from pathlib import Path
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import BadRequest
from .ui.commands import CATEGORIES, visible
from .xp.telegraph_manager import node, cover_node
from .xp.xp_cover_manager import verify_cover

TITLES = {
    'General': 'general', 'Voice': 'voice chat', 'Media': 'media', 'Stats': 'stats and profiles',
    'Fun': 'fun', 'Games': 'games', 'Mod': 'moderation', 'Feeds': 'feeds',
    'Covers': 'covers', 'Owner': 'owner',
}


def _soft(text):
    return text[:1].lower() + text[1:] if text[1:2].islower() or len(text) < 2 else text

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

    def _nodes(self,chat_id,owner=False,available=None):
        rows=visible(admin=True,owner=owner,available=available)
        nodes=[]
        cover=self.cover(chat_id)
        if cover:nodes.append(cover_node(cover))
        nodes.append(node('p',f'{len(rows)} commands, tap one in the chat or type it. '
                          'the ones marked admins need group admin rights'))
        for cat in CATEGORIES:
            part=[c for c in rows if c.category==cat]
            if not part:continue
            nodes.append(node('h4',TITLES.get(cat,cat.lower())))
            items=[]
            for c in sorted(part,key=lambda c:(c.admin,c.name)):
                bits=[node('code','/'+c.name),'  '+_soft(c.description)]
                if c.admin and cat not in ('Owner','Covers','Feeds'):
                    bits.append(node('em','  · admins'))
                items.append(node('li',*bits))
            nodes.append(node('ul',*items))
        nodes.append(node('hr'))
        nodes.append(node('p',node('em','stats only count what the bot saw after it joined')))
        return nodes

    async def page(self,chat_id,owner=False,available=None):
        key=chat_id if chat_id<0 else 0
        kind='help_v8_owner' if owner else 'help_v8'
        content=self._nodes(key,owner,available)
        try:
            return await self.s.xp.publisher.publish(key,0,kind,'behanc · commands',content)
        except Exception:
            existing=await self.s.xp.db.get_page(key,0,kind)
            if existing and existing.get('url'):
                return existing['url']
            raise

    async def send_link(self,message,chat_id,owner=False,available=None):
        async with self.lock:
            url=await self.page(chat_id,owner,available)
        text=('all the commands r here\n\n'
              '<a href="'+html.escape(url,quote=True)+'">behanc · commands</a>')
        markup=InlineKeyboardMarkup([[InlineKeyboardButton('open',url=url)]])
        opts=LinkPreviewOptions(is_disabled=False,url=url,prefer_large_media=True)
        try:
            return await message.reply_text(text,parse_mode='HTML',link_preview_options=opts,
                                            reply_markup=markup,do_quote=False)
        except BadRequest as exc:
            if 'preview' not in str(exc).lower():raise
            return await message.reply_text(text,parse_mode='HTML',reply_markup=markup,do_quote=False)
