"""/profile: Bot API data only; reply, resolvable mention, or sender."""
from __future__ import annotations
import asyncio
from io import BytesIO
import logging
import re
import time
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters, MessageEntity
from telegram.ext import ApplicationHandlerStop, CommandHandler
from telegram.error import BadRequest, TimedOut, NetworkError
from ..behanc_maintenance.delivery import send_with_recovery, install as install_delivery

from .renderer import Profile, render

LOG=logging.getLogger('behanc.profile')
GROUP=-1_000_009
_USERNAME=re.compile(r'[A-Za-z0-9_]{5,32}\Z')


def _profile_keyboard(username):
    """Never create a private tg://user?id button that Telegram may reject."""
    value = str(username or '').strip().lstrip('@')
    if not _USERNAME.fullmatch(value):
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton('Send Message', url='https://t.me/'+value)]])


def _privacy_restricted(error):
    if not isinstance(error, BadRequest):
        return False
    text = str(error).lower().replace(' ', '_').replace('-', '_')
    return 'button_user_privacy_restricted' in text


async def allowed(service, update):
    gen=getattr(service,'behanc_gen',None)
    if gen is not None and callable(getattr(gen,'allowed',None)):
        return bool(await gen.allowed(update))
    chat=update.effective_chat
    if not chat or chat.type not in ('private','group','supergroup'):return False
    if chat.type=='private':return True
    mg=getattr(service,'multigroup',None)
    fn=getattr(mg,'is_allowed',None)
    if callable(fn):
        ok=fn(chat.id)
        return bool(await ok if asyncio.iscoroutine(ok) else ok)
    ident=getattr(service.config,'chat_id',None)
    return ident is not None and chat.id==ident


async def resolve(update,context):
    msg=update.effective_message
    reply=getattr(msg,'reply_to_message',None)
    if reply:
        return getattr(reply,'from_user',None) or getattr(reply,'sender_chat',None)
    args=list(getattr(context,'args',None) or [])
    # Bare 'profile @handle' has no context.args (it is not a BotCommand).
    if not args:
        raw=str(getattr(msg, 'text', '') or '')
        m=re.fullmatch(r'\s*profile(?:@[A-Za-z0-9_]{5,32})?\s+(@[A-Za-z0-9_]{5,32})\s*',raw,re.I)
        if m: args=[m.group(1)]
    if not args:
        return update.effective_user
    mention=' '.join(args).strip()
    if not re.fullmatch(r'@[A-Za-z0-9_]{5,32}',mention):
        # Telegram text_mention entities have a real `user`, unlike @text.
        for e in getattr(msg,'entities',None) or []:
            if e.type == MessageEntity.TEXT_MENTION and getattr(e,'user',None):
                return e.user
        return None
    try:
        full=await asyncio.wait_for(context.bot.get_chat(mention),timeout=5)
        if getattr(full,'type',None)=='private':return full
    except (Exception, asyncio.TimeoutError):pass
    # A bot cannot resolve arbitrary private @handles through Bot API.
    return None


async def avatar_bytes(bot, user_id, chat_photo=None):
    """Try profile photo list first, then ChatFullInfo.photo; fail closed.

    The Bot API cannot bypass a user's photo privacy restrictions.
    """
    ids=[]
    try:
        photos=await asyncio.wait_for(bot.get_user_profile_photos(user_id,limit=1),timeout=6)
        for group in (getattr(photos,'photos',None) or ())[:1]:
            for image in sorted(group,key=lambda p:getattr(p,'width',0)*getattr(p,'height',0),reverse=True):
                if getattr(image,'file_size',0) and image.file_size>8_000_000:
                    continue
                if getattr(image,'file_id',None):ids.append(image.file_id)
    except asyncio.CancelledError:raise
    except Exception as exc:
        LOG.info('profile photo_list_unavailable kind=%s',type(exc).__name__)
    # get_chat(user_id) may return a visible ChatFullInfo.photo even when
    # get_user_profile_photos() yields an empty list.
    for field in ('big_file_id','small_file_id'):
        value=getattr(chat_photo,field,None)
        if value and value not in ids:ids.append(value)
    for file_id in ids[:5]:
        try:
            f=await asyncio.wait_for(bot.get_file(file_id),timeout=8)
            raw=bytes(await asyncio.wait_for(f.download_as_bytearray(),timeout=16))
            if 128 <= len(raw) <= 8_000_000:
                return raw
        except asyncio.CancelledError:raise
        except Exception as exc:
            LOG.info('profile photo_fetch_unavailable kind=%s',type(exc).__name__)
    LOG.info('profile photo_not_accessible user_id=%s candidates=%s',user_id,len(ids))
    return None


async def get_bio(bot, user_id):
    try:
        info=await asyncio.wait_for(bot.get_chat(user_id),timeout=6)
        return getattr(info,'bio',None),getattr(info,'username',None),getattr(info,'photo',None)
    except asyncio.CancelledError:raise
    except Exception as exc:
        LOG.info('profile get_chat_unavailable kind=%s',type(exc).__name__)
        return None,None,None


class Runtime:
    def __init__(self,app,service):
        self.app=app;self.service=service
        self.busy=asyncio.Semaphore(2)
        self.seen=set()
        self.tasks=set()

    async def _notice(self,update,context,text):
        msg=update.effective_message
        user=update.effective_user
        await send_with_recovery(context.bot,'send_message',chat_id=msg.chat_id,
            request_message_id=msg.message_id,
            requester_id=getattr(user,'id',None),
            requester_name=getattr(user,'full_name',''),
            requester_username=getattr(user,'username',None),
            thread_id=getattr(msg,'message_thread_id',None),
            tracker=getattr(self.service,'behanc_delivery_tracker',None),
            text=text)

    async def handle(self,update,context):
        msg=update.effective_message
        if msg is None:raise ApplicationHandlerStop
        token=(msg.chat_id,msg.message_id)
        if token in self.seen:raise ApplicationHandlerStop
        if len(self.tasks)>=4:
            try:await self._notice(update,context,'Perfil ocupado. Tente novamente.')
            except Exception:pass
            raise ApplicationHandlerStop
        self.seen.add(token)
        if len(self.seen)>1500:self.seen={token}
        task=asyncio.create_task(self._process(update,context),name='behanc_profile')
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        raise ApplicationHandlerStop

    async def _process(self,update,context):
        msg=update.effective_message
        if not msg:return
        started=time.monotonic()
        try:
            if not await allowed(self.service,update):return
            user=await resolve(update,context)
            if user is None or getattr(user,'id',None) is None or getattr(user,'type',None) in ('group','supergroup','channel'):
                await self._notice(update,context,'Não foi possível consultar esse perfil. Use /profile em resposta a uma mensagem.')
                return
            uid=user.id
            bio,uname,chat_photo=await get_bio(context.bot,uid)
            av=await avatar_bytes(context.bot,uid,chat_photo)
            uname=getattr(user,'username',None) or uname
            first=getattr(user,'first_name',None) or ''
            last=getattr(user,'last_name',None) or ''
            name=(first+' '+last).strip()
            if not name and hasattr(user,'full_name'):name=str(user.full_name)
            async with self.busy:
                photo=await asyncio.wait_for(asyncio.to_thread(render,Profile(name,uname,bio,av)),timeout=20)
            file=BytesIO(photo);file.name='BEHANC_profile.png'
            # Avoid a private tg://user?id button: Telegram may forbid it
            # under the subject's privacy settings. The card remains public.
            keyboard=_profile_keyboard(uname)
            who=update.effective_user
            fields=dict(
                chat_id=msg.chat_id,
                request_message_id=msg.message_id,
                requester_id=getattr(who,'id',None),
                requester_name=getattr(who,'full_name','') or getattr(who,'first_name',''),
                requester_username=getattr(who,'username',None),
                thread_id=getattr(msg,'message_thread_id',None),
                tracker=getattr(self.service,'behanc_delivery_tracker',None),
                photo=file,read_timeout=35,write_timeout=50,connect_timeout=10,
            )
            if keyboard is not None:
                fields['reply_markup']=keyboard
            try:
                await send_with_recovery(context.bot,'send_photo',**fields)
            except BadRequest as exc:
                # A failed keyboard validation definitively rejects this send;
                # one safe retry without the button preserves the rendered card.
                if keyboard is None or not _privacy_restricted(exc):
                    raise
                LOG.info('profile button_privacy_restricted chat=%s request=%s; sending card without button',
                         msg.chat_id,msg.message_id)
                fields.pop('reply_markup',None)
                file.seek(0)
                await send_with_recovery(context.bot,'send_photo',**fields)
            LOG.info('profile delivered chat=%s request=%s elapsed=%.2f',msg.chat_id,msg.message_id,time.monotonic()-started)
        except asyncio.CancelledError:raise
        except (TimedOut,NetworkError,asyncio.TimeoutError) as exc:
            # A transport timeout may occur AFTER Telegram accepted the photo.
            # Never resend or publish a second error notice in this case.
            LOG.warning('profile telegram_transport_unavailable chat=%s request=%s type=%s retry=disabled',
                        msg.chat_id,msg.message_id,type(exc).__name__)
        except BadRequest as exc:
            LOG.warning('profile telegram_rejected chat=%s request=%s reason=%s',
                        msg.chat_id,msg.message_id,str(exc)[:150])
            try:
                await self._notice(update,context,'Não foi possível enviar este perfil.')
            except (TimedOut,NetworkError,asyncio.TimeoutError):
                pass
            except Exception:
                pass
        except Exception as exc:
            LOG.exception('profile failed chat=%s request=%s type=%s',msg.chat_id,msg.message_id,type(exc).__name__)
            try:
                await self._notice(update,context,'Não foi possível gerar o perfil.')
            except Exception:pass


def install(app,service):
    if getattr(service,'behanc_profile',None) is not None:return service.behanc_profile
    for handlers in app.handlers.values():
        for h in handlers:
            if 'profile' in set(getattr(h,'commands',())):
                raise RuntimeError('SAFE STOP | conflicting /profile handler detected')
    install_delivery(app,service)
    r=Runtime(app,service)
    app.add_handler(CommandHandler('profile',r.handle),group=GROUP)
    service.behanc_profile=r
    LOG.info('profile registered: conditional Telegram fields + reply Send Message')
    return r
