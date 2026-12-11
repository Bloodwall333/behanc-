"""Telegram handlers and lifecycle for MediaGuard XP; additive to existing bot."""
from __future__ import annotations
from ..mg114_photos import photo_bytes as _mg114_photo_bytes  # MG114_PHOTO_IMPORT
import asyncio
import html
import io
import logging
import time
from pathlib import Path

from telegram import LinkPreviewOptions
from telegram.ext import CommandHandler,MessageHandler,filters
from .database_manager import XPDatabase
from .xp_engine import calculate_progress
from .message_tracker import eligible,signature
from .profile_manager import get_profile
from .ranking_manager import get_top_users
from .profile_renderer import generate_level_card
from .ranking_renderer import generate_ranking_card
from .w_blackglass_v62726 import generate_w_card
from .photo_delivery_v6132 import deliver_photo
from .im_visual import generate_im_card
from .w_cover import W_COVER_ADMIN_ID, load_w_cover, save_w_cover, remove_w_cover
from .xp_scheduler import XPScheduler
from .cache_manager import TTLCache
from .telegraph_manager import XPGraphPublisher,publish_telegraph_profile,ranking_nodes
from .xp_cover_manager import verify_cover
from .card_assets_v6140 import get_cover, set_cover

LOG=logging.getLogger('media_guard.xp')

class XPController:
    def __init__(self,service):
        self.service=service
        self.db=XPDatabase(Path(service.config.data_dir)/'xp'/'experience.sqlite3')
        self.publisher=XPGraphPublisher(self.db,service.config.data_dir)
        self.scheduler=XPScheduler(self)
        self.avatars=TTLCache(size=128,ttl=600)
        self.render_sem=asyncio.Semaphore(2)
        self.started=False
        self._ranking_last={}

    async def open(self):
        await self.db.open()

    async def start(self):
        self.started=True
        await self.scheduler.start()

    async def close(self):
        self.started=False
        await self.scheduler.stop()
        await self.publisher.close()
        await self.db.close()

    def install(self,app):
        # The public XP interface is /im; /w alone opens the top-ten ranking.
        # Tracking and the owner settings handler remain active internally.
        from .w_blackglass_route_v62726 import install_priority_w_v62726  # MG_W_PRIORITY_ROUTE_V62726
        install_priority_w_v62726(self, app)
        for name,func in [('im',self.im),('w',self.ranking),
                          ('visualcover',self.visualcover),('wcover',self.wcover),
                          ('xpcover',self.xpcover),('xpsettings',self.settings)]:
            app.add_handler(CommandHandler(name,func))
        from functools import partial
        from .podium_commands_v624 import top3, mcover, icover
        for name, function in [('d', top3), ('mcover', mcover), ('icover', icover)]:
            app.add_handler(CommandHandler(name, partial(function, self)))
        app.add_handler(CommandHandler('xplevelbg', self.xplevelbg))  # MG_XP_LEVELUP_COMPAT_6279
        app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.COMMAND,self.track),group=4)
        from .. import handlers
        hidden={'xp','rank','ranking','profile'}
        handlers.COMMON[:]=[row for row in handlers.COMMON if row[0] not in hidden]
        for name,description in [('im','Show your experience profile'),
                                 ('w','Show the group top ten')]:
            if not any(row[0]==name for row in handlers.COMMON):
                handlers.COMMON.append((name,description))
        for name, description in [('d', 'Top 3 active chat members')]:
            if not any(row[0] == name for row in handlers.COMMON):
                handlers.COMMON.append((name, description))
        for name, description in [('mcover','Set the top three logo'),
                                  ('icover','Set global or member level banner')]:
            if not any(row[0] == name for row in handlers.OWNER_ONLY):
                handlers.OWNER_ONLY.append((name, description))
        if not any(row[0]=='xpsettings' for row in handlers.ADMIN):
            handlers.ADMIN.append(('xpsettings','Configure group experience'))

    async def avatar(self,user_id):
        # MG42_INTEGRITY: same user's override or current bot-visible photo.
        from ..native_avatar_v62881 import user_photo_from_service
        return await user_photo_from_service(self.service, user_id)

    async def is_admin(self,update):
        member=await update.effective_chat.get_member(update.effective_user.id)
        if member.status not in ('creator','administrator'):
            raise PermissionError('group administrators only')

    async def tell(self,update,text,*,preview=False):
        from telegram.error import BadRequest
        kwargs={'parse_mode':'HTML'}
        if preview:
            kwargs['link_preview_options']=LinkPreviewOptions(is_disabled=False,prefer_large_media=True,show_above_text=True)
        try:
            return await update.effective_message.reply_text(text,do_quote=True,**kwargs)
        except BadRequest as exc:
            if 'message to be replied not found' not in str(exc).lower():
                raise
            return await update.effective_chat.send_message(text,**kwargs)

    async def track(self,update,context):
        m=update.effective_message
        if not self.started or not m or not eligible(m):return
        cid=m.chat_id;u=m.from_user
        try:
            prefs=await self.db.privacy(u.id)
            if not prefs.get('tracking_enabled',1):return
            config=await self.db.settings(cid)
            if not config['enabled']:return
            from .user_files_manager import media_type
            # MG_XP_SAFE_USER_62720
            await self.db.accept(chat_id=cid,user_id=u.id,message_id=m.message_id,
                name=str(getattr(u,'full_name',None) or getattr(u,'username',None) or f'Usuário {u.id}')[:100],username=u.username[:64] if u.username else None,
                timestamp=int(m.date.timestamp()),fingerprint=signature(m),
                media=bool(media_type(m)),media_kind=media_type(m),antispam=bool(config['antispam']),
                announce=bool(config['announce']))
        except Exception as exc:
            LOG.exception('xp message processing failure: %s',type(exc).__name__)

    def group_only(self,update):
        if not update.effective_chat or update.effective_chat.type not in ('group','supergroup'):
            raise ValueError('this command is available inside a monitored group')

    async def xp(self,update,context):
        try:
            self.group_only(update)
            args=[a.casefold() for a in context.args]
            me=update.effective_user.id
            if args[:1]==['publish']:
                if len(args)!=2 or args[1] not in ('on','off'):
                    raise ValueError('use /im publish on|off')
                await self.db.set_privacy(me,args[1]=='on')
                await self.tell(update,'profile publication '+('enabled' if args[1]=='on' else 'disabled')+
                    '. earlier public pages may remain accessible.')
                return
            if args[:1]==['detail']:
                if len(args)!=2 or args[1] not in ('on','off'):
                    raise ValueError('use /im detail on|off')
                await self.db.set_detail(me,args[1]=='on')
                await self.tell(update,'detailed public profile statistics '+('enabled' if args[1]=='on' else 'disabled'))
                return
            if args[:1]==['tracking']:
                if len(args)!=2 or args[1] not in ('on','off'):
                    raise ValueError('use /im tracking on|off')
                await self.db.set_tracking(me,args[1]=='on')
                await self.tell(update,'experience tracking '+('enabled' if args[1]=='on' else 'disabled'))
                return
            if args[:1]==['delete']:
                if len(args)<2 or args[1]!='confirm':
                    await self.tell(update,'this deletes stored xp, group statistics and personal history.\n'
                        'to confirm: <code>/im delete confirm</code>')
                    return
                await self.db.delete_user(me)
                await self.db.set_tracking(me,False)
                self.avatars.invalidate(me)
                await self.tell(update,'your stored experience data was deleted; tracking is disabled. '
                    'previously published Telegraph pages may remain externally accessible.')
                return
            if args[:1]==['page']:
                await self.public_profile(update,me)
                return
            await self.im(update,context)
        except (ValueError,PermissionError) as exc:
            await self.tell(update,html.escape(str(exc)))

    async def im(self,update,context):
        """One professional JPEG for the command issuer, reply target, or known @username."""
        try:
            self.group_only(update)
            u = update.effective_user
            chat = update.effective_chat
            # Keep private XP controls accessible through /im without exposing
            # deprecated /xp, /rank, /ranking, or /profile commands.
            if context.args and context.args[0].casefold() in ('publish', 'detail', 'tracking', 'delete', 'page'):
                return await self.xp(update, context)
            reply = getattr(update.effective_message, 'reply_to_message', None)
            if reply and reply.from_user and not reply.from_user.is_bot:
                uid = reply.from_user.id
            elif context.args and context.args[0].startswith('@'):
                username = context.args[0][1:]
                if not username or len(username) > 32:
                    raise ValueError('invalid username')
                async with self.db.db.execute(
                    'SELECT user_id FROM xp_users WHERE chat_id=? AND username=? COLLATE NOCASE LIMIT 1',
                    (chat.id, username)) as cursor:
                    found = await cursor.fetchone()
                if not found:
                    return await self.tell(update, 'this user has no recorded messages in this group')
                uid = found[0]
            elif context.args:
                raise ValueError('use /im or reply to a member, or /im @username')
            else:
                uid = u.id
            stats = await get_profile(self.db, chat.id, uid)
            if not stats:
                return await self.tell(update, 'no legitimate messages recorded for this member yet')
            days = await self.db.daily(chat.id, uid)
            # Today's rank is based on accepted messages today, never on XP totals.
            # No daily messages => unranked (em dash), as in the reference card.
            today = time.strftime('%Y-%m-%d', time.gmtime())
            count_today = next((int(x.get('messages') or 0) for x in days if x.get('day') == today), 0)
            if count_today:
                async with self.db.db.execute(
                    'SELECT COUNT(*)+1 FROM xp_daily WHERE chat_id=? AND day=? '
                    'AND (messages>? OR (messages=? AND user_id<?))',
                    (chat.id, today, count_today, count_today, uid)) as cursor:
                    result = await cursor.fetchone()
                stats['today_rank'] = int(result[0]) if result else None
            else:
                stats['today_rank'] = None
            avatar = await self.avatar(uid)
            async with self.render_sem:
                photo = await asyncio.to_thread(generate_im_card, stats, avatar, days)
            await deliver_photo(message=update.effective_message, bot=self.service.bot,
                chat_id=chat.id, data=photo, filename='xp_profile.jpg',
                logger=LOG, label='im')
        except (ValueError,PermissionError) as exc:
            await self.tell(update,html.escape(str(exc)))
        except Exception as exc:
            LOG.warning('XP /im render failure | cause=%s', type(exc).__name__)

    async def public_profile(self,update,user_id):
        self.group_only(update)
        p=await self.db.privacy(user_id)
        if not p['publish_profile']:
            return await self.tell(update,'public profile is disabled. use /im publish on first')
        stats=await get_profile(self.db,update.effective_chat.id,user_id)
        if not stats:
            return await self.tell(update,'no statistics recorded yet')
        if not (await self.db.settings(update.effective_chat.id))['telegraph']:
            return await self.tell(update,'Telegraph pages are disabled for this group')
        try:
            history=await self.db.history(stats['chat_id'],stats['user_id'])
            days=await self.db.daily(stats['chat_id'],stats['user_id'])
            stats['media_categories']=await self.db.media_categories(stats['chat_id'],stats['user_id'])
            cover=await self.db.get_cover(stats['chat_id'])
            url=await publish_telegraph_profile(self.publisher,stats,history,days,cover,bool(p['detailed']))
            await self.tell(update,f'<a href="{html.escape(url,quote=True)}">open your experience profile</a>',preview=True)
        except Exception as exc:
            LOG.warning('xp profile page unavailable: %s',type(exc).__name__)
            await self.tell(update,'Telegraph is temporarily unavailable; your statistics remain saved')

    async def ranking(self,update,context):
        """/w sends exactly one data-driven ranking image, with no progress flood."""
        try:
            self.group_only(update)
            cid = update.effective_chat.id
            now = time.monotonic()
            if now - self._ranking_last.get(cid, -1e10) < 12:
                return  # Quiet rate limiting: no extra message.
            self._ranking_last[cid] = now
            rows = await get_top_users(self.db, cid, 10)
            if not rows:
                return await self.tell(update, 'o ranking aparecerá após as primeiras mensagens válidas')
            # Bounded avatar requests; do not make a slow profile server delay every row.
            async def one_avatar(row):
                async with avatar_semaphore:
                    try:
                        return row['user_id'], await asyncio.wait_for(self.avatar(row['user_id']), 3.0)
                    except (Exception, asyncio.TimeoutError):
                        return row['user_id'], None
            avatar_semaphore = asyncio.Semaphore(5)
            avatars = dict(await asyncio.gather(*(one_avatar(row) for row in rows)))
            banner = await asyncio.to_thread(get_cover, self.service.config.data_dir, cid, 'ranking')
            async with self.render_sem:
                photo = await asyncio.to_thread(generate_w_card, rows, avatars,
                                                update.effective_chat.title or 'grupo', banner)
            await deliver_photo(message=update.effective_message, bot=self.service.bot,
                                chat_id=cid, data=photo, filename='xp_ranking.jpg',
                                brand_dir=self.service.config.data_dir,
                                logger=LOG, label='w')
        except Exception as exc:
            LOG.warning('XP /w render failure | cause=%s', type(exc).__name__)

    async def visualcover(self,update,context):
        """Administrator-controlled, validated direct-image URL. /visualcover kind URL|remove."""
        try:
            self.group_only(update)
            await self.is_admin(update)
            if update.effective_user.id != W_COVER_ADMIN_ID:
                raise PermissionError('only the owner may change visual covers')
            cid=update.effective_chat.id
            if not context.args or context.args[0].lower() not in {'xp','level','ranking','philosophy','admin'}:
                raise ValueError('Use /visualcover xp|level|ranking|philosophy|admin URL|remove|status')
            kind=context.args[0].lower()
            if len(context.args)==1 or context.args[1].lower()=='status':
                stored=await asyncio.to_thread(get_cover,self.service.config.data_dir,cid,kind)
                return await self.tell(update,f'{kind} cover: '+('available' if stored else 'default'))
            if len(context.args)!=2:
                raise ValueError('Use /visualcover KIND URL|remove')
            active=await set_cover(self.service,cid,kind,context.args[1])
            await self.tell(update,kind+' cover '+('saved' if active else 'removed'))
        except (ValueError,PermissionError) as exc:
            await self.tell(update,html.escape(str(exc)))
        except Exception as exc:
            LOG.warning('VISUAL COVER | failure=%s',type(exc).__name__)
            await self.tell(update,'Cover unavailable. Use a direct public HTTPS image URL.')

    async def wcover(self,update,context):
        """Persistent /w header image; only the exact authorized user can change it."""
        try:
            self.group_only(update)
            cid = update.effective_chat.id
            if not context.args or context.args[0].casefold() in ('status', 'show'):
                existing = await asyncio.to_thread(load_w_cover, self.service.config.data_dir, cid)
                return await self.tell(update, 'w cover: configured' if existing else 'w cover: not configured')
            if update.effective_user.id != W_COVER_ADMIN_ID:
                raise PermissionError('only the authorized owner may change the ranking cover')
            if len(context.args) != 1:
                raise ValueError('use /wcover https://direct-image.jpg or /wcover remove')
            if context.args[0].casefold() in ('remove', 'off', 'clear'):
                await remove_w_cover(self.service, cid)
                return await self.tell(update, 'w cover removed')
            await save_w_cover(self.service, cid, context.args[0])
            await self.tell(update, 'w cover updated')
        except (PermissionError, ValueError) as exc:
            await self.tell(update, html.escape(str(exc)))
        except Exception as exc:
            LOG.warning('ranking cover failed: %s', type(exc).__name__)
            await self.tell(update, 'unable to validate the public ranking image')

    async def xpcover(self,update,context):
        try:
            self.group_only(update)
            await self.is_admin(update)
            if update.effective_user.id != W_COVER_ADMIN_ID:
                raise PermissionError('only the owner may change the Telegraph cover')
            cid=update.effective_chat.id
            arg=context.args[0] if context.args else 'status'
            if arg.casefold() in ('status','show'):
                old=await self.db.get_cover(cid)
                return await self.tell(update,'Telegraph cover: '+('configured' if old else 'not configured'))
            if arg.casefold() in ('off','remove','clear'):
                await self.db.set_cover(cid,'')
                return await self.tell(update,'Telegraph cover removed')
            cover=await verify_cover(self.service,arg)
            await self.db.set_cover(cid,cover)
            await self.tell(update,'Telegraph cover saved; existing pages refresh on the next publication')
        except (ValueError,PermissionError) as exc:
            await self.tell(update,html.escape(str(exc)))
        except Exception as exc:
            LOG.warning('cover validation failed %s',type(exc).__name__)
            await self.tell(update,'unable to validate the public image URL')

    async def xplevelbg(self,update,context):
        from .levelup_cover_v6279 import load_levelup_cover, save_levelup_cover, remove_levelup_cover
        try:
            self.group_only(update)
            await self.is_admin(update)
            cid=update.effective_chat.id
            arg=context.args[0] if context.args else 'status'
            if arg.casefold() in ('status','show'):
                existing=await asyncio.to_thread(load_levelup_cover,self.service.config.data_dir,cid)
                return await self.tell(update,'level-up background: '+('configured' if existing else 'default'))
            if arg.casefold() in ('off','remove','clear'):
                await remove_levelup_cover(self.service,cid)
                return await self.tell(update,'level-up background removed')
            if len(context.args)!=1:
                raise ValueError('use /xplevelbg https://direct-image.jpg or /xplevelbg remove')
            await save_levelup_cover(self.service,cid,arg)
            await self.tell(update,'level-up background updated')
        except (ValueError,PermissionError) as exc:
            await self.tell(update,html.escape(str(exc)))
        except Exception as exc:
            LOG.warning('level-up background unavailable: %s',type(exc).__name__)
            await self.tell(update,'unable to validate image URL')

    async def settings(self,update,context):
        try:
            self.group_only(update)
            await self.is_admin(update)
            cid=update.effective_chat.id
            if len(context.args)==2:
                key,val=context.args[0].casefold(),context.args[1].casefold()
                if val not in ('on','off'):
                    raise ValueError('use /xpsettings option on|off')
                await self.db.set_setting(cid,key,val=='on')
            elif context.args:
                raise ValueError('use /xpsettings [enabled|announce|telegraph|image_ranking|antispam] [on|off]')
            s=await self.db.settings(cid)
            await self.tell(update,'<b>xp settings</b>\n<blockquote>'+
                '\n'.join(f'{k}: {"on" if v else "off"}' for k,v in s.items())+
                '</blockquote>')
        except (ValueError,PermissionError) as exc:
            await self.tell(update,html.escape(str(exc)))
