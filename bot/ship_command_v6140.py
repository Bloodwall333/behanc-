"""User-resolved, non-deterministic compatibility visuals and owner-controlled branding."""
from __future__ import annotations
import asyncio,logging,re,html
from telegram.ext import CommandHandler
from .ship_cover_v6142 import W_COVER_ADMIN_ID, load_ship_cover, save_ship_cover, remove_ship_cover
from .xp.photo_delivery_v6132 import deliver_photo
LOG=logging.getLogger('media_guard.ship')

class ShipCommand:
    def __init__(self,service):
        self.s=service
        self.sem=asyncio.Semaphore(2)
    async def command(self,update,context):
        m=update.effective_message;chat=update.effective_chat
        if not m or not chat or chat.type not in ('supergroup','group'):
            return
        if not self.s.gate.allow(('ship',chat.id,update.effective_user.id),2,30):
            return
        args=list(context.args or [])
        if len(args)!=2 or args[0].lower()==args[1].lower():
            await m.reply_text('Use /ship @user1 @user2 with two different members.',do_quote=False)
            return
        results=[]
        for handle in args:
            if not re.fullmatch(r'@[a-zA-Z0-9_]{5,32}',handle):
                await m.reply_text('Both participants must have known @usernames.',do_quote=False)
                return
            async with self.s.xp.db.db.execute('SELECT user_id,name,username FROM xp_users '
                      'WHERE chat_id=? AND username=? COLLATE NOCASE LIMIT 1',
                      (chat.id,handle[1:])) as cursor:
                result=await cursor.fetchone()
            if result is None:
                await m.reply_text('A participant is not yet recorded in this group.',do_quote=False)
                return
            results.append(result)
        if results[0]['user_id']==results[1]['user_id']:
            await m.reply_text('Choose two different members.',do_quote=False)
            return
        async with self.sem:
            photos=await asyncio.gather(*(self.s.xp.avatar(row['user_id']) for row in results))
            names=[('@'+r['username'] if r['username'] else r['name']) for r in results]
            icon = await asyncio.to_thread(load_ship_cover, self.s.config.data_dir, chat.id)
            from .ultraviolet.runtime import render_ship, _score
            score=_score(results[0]['user_id'],results[1]['user_id'])
            data=await asyncio.to_thread(render_ship,names[0],names[1],*photos,score,icon)
            sent=await deliver_photo(message=m,bot=self.s.bot,chat_id=chat.id,
                       data=data,filename='ship_result.jpg',logger=LOG,label='ship')
            if sent is None: LOG.warning('SHIP | Telegram photo delivery unavailable')

    async def cover_command(self, update, context):
        message, chat, user = update.effective_message, update.effective_chat, update.effective_user
        if not message or not chat or chat.type not in ('group', 'supergroup'):
            return
        if not user or user.id != W_COVER_ADMIN_ID:
            await message.reply_text('Only the owner may change the ship cover.', do_quote=False)
            return
        arg = (context.args[0].strip() if context.args else 'status')
        try:
            if arg.casefold() in ('status', 'show'):
                existing = await asyncio.to_thread(load_ship_cover, self.s.config.data_dir, chat.id)
                return await message.reply_text('ship cover: configured' if existing else 'ship cover: not configured', do_quote=False)
            if arg.casefold() in ('remove', 'off', 'clear'):
                await remove_ship_cover(self.s, chat.id)
                return await message.reply_text('ship cover removed', do_quote=False)
            await save_ship_cover(self.s, chat.id, arg)
            await message.reply_text('ship cover updated', do_quote=False)
        except (ValueError, PermissionError) as exc:
            await message.reply_text(html.escape(str(exc)), do_quote=False)
        except Exception as exc:
            LOG.warning('SHIP COVER | failure=%s', type(exc).__name__)
            await message.reply_text('Unable to validate the public ship image.', do_quote=False)
    def install(self,app):
        app.add_handler(CommandHandler('ship',self.command))
        app.add_handler(CommandHandler('shipcover',self.cover_command))
