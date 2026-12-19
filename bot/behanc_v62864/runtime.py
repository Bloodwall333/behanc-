"""Integrate after the existing Behanc presentation and permission layers."""
from __future__ import annotations
import asyncio
from dataclasses import replace
import functools
import hashlib
import html
import inspect
import io
import json
import re
import time
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, TypeHandler
from ..behanc_v62862.commands import DESCRIPTIONS, PublicError
from ..behanc_v62862.capabilities import ADMIN, OWNER, VOICE, registered
from ..behanc_v62862.presentation import preserve_content
from .music import Music
from .reputation import Reputation, admin, minimal
from .search import Search, canonical
from .store import Store, day_at

DESCS = {
    'rep':'give one reputation point per day',
    'repstatus':'view reputation and daily progress',
    'reppolicy':'manage the reputation system',
    'remove':'remove a pending track',
    'q':'create a green glass quote card',
}
REMOVED = frozenset({'np','song','cover','fav','favs','unfav','history','replay',
                     'afk','id','reps','repboard'})
REMOVED = REMOVED | frozenset({'doc', 'search'})  # Remove only these two commands


def filtered_command_data(data):
    # BEHANC_CONSOLIDATED_1_FILTER: use registered handlers, including newer AFK.
    from ..behanc_consolidated.menus import reconcile
    return reconcile(data)


def retire_handlers(app):
    for group,handlers in list(app.handlers.items()):
        for handler in list(handlers):
            names=set(getattr(handler,'commands',()))
            if not names.intersection(REMOVED):
                continue
            remaining=names-REMOVED
            if remaining:
                handler.commands=frozenset(remaining)
            else:
                app.remove_handler(handler,group)
PUBLIC = frozenset({
    'start','help','v','ivm','ginfo','admins','who','me','im','msg','actv','w','d','xp','level',
    'quiz','quizmed','quizhard','quizeasy','ship','play','music','queue','nowplaying',
    'callhealth','download','trs','translate','ocr','transcribe','transcription',
    'pick','vote','riddle','ttt','coin','cf','news','f','quote','philosophy',
    *DESCS,
}) - {'reppolicy','remove'}


def duration(n):
    return str(int(n)//60)+':'+str(int(n)%60).zfill(2) if n else '?'


class Runtime:
    def __init__(self, runtime):
        self.r, self.s = runtime, runtime.s
        self.db = Store(self.s.config.data_dir)
        self.rep = Reputation(runtime, self.db)
        self.search = Search(self.s)
        self.music = Music(runtime, self.db, self.search)
        self.ready = False
        self.closed = False
        self.task = None
        self.handlers = []
        self.transport = None
        self.recent_text = {}
        self.known_members = {}
        self.observed_days = set()
        self.menu_task = None

    async def staff(self, chat, user):
        if user == self.r.owner:
            return True
        if (chat, user) in self.rep.managed:
            return False
        member = await self.r.bot.get_chat_member(chat, user)
        if not self.ready:
            return str(member.status)=='creator'
        return admin(member) and not minimal(member)

    def group(self, update, *, voice=False):
        chat = self.r.commands.group(update)
        if voice:
            self.s.music.check_group(chat.id, voice=True)
        return chat

    async def target(self, update, args, *, self_default=False):
        args = list(args)
        msg = update.effective_message
        for ent in getattr(msg, 'entities', ()) or ():
            if str(ent.type) == 'text_mention' and getattr(ent, 'user', None):
                return ent.user.id
        if args and args[0].startswith('@'):
            uid = await self.db.call('resolve', update.effective_chat.id, args[0][1:])
            if uid:
                await self.r.commands.member(update.effective_chat.id, uid)
                return uid
        uid, rest = await self.r.commands.target(update, args, self_default=self_default)
        if rest:
            raise PublicError('reply to a member or use @username')
        await self.r.commands.member(update.effective_chat.id, uid)
        return uid

    async def say(self, update, text, *, preserve=False):
        return await self.r.say(update, text, preserve=preserve)

    async def observe(self, update, context):
        msg, user, chat = update.message, update.effective_user, update.effective_chat
        if (not self.ready or not msg or not user or user.is_bot or not chat or
                chat.type not in ('group','supergroup') or not self.r.allowed(chat.id) or
                getattr(msg,'sender_chat',None)):
            return
        ident=(chat.id,user.id)
        known=self.known_members.get(ident)
        now=time.monotonic()
        if not known or known[:2]!=(user.username,user.full_name) or now-known[2]>120:
            await self.db.call('member',chat.id,user.id,user.username,user.full_name)
            self.known_members[ident]=(user.username,user.full_name,now)
        if len(self.known_members)>4096:
            self.known_members={k:v for k,v in self.known_members.items() if now-v[2]<120}
        observed=(chat.id,day_at())
        if observed not in self.observed_days:
            observed_day = await self.db.call('meta','coverage_day:'+str(chat.id))
            await self.db.call('coverage',chat.id,day_at(),
                observed_day is not None and not self.rep.poll_failed and
                time.time()-self.rep.last_poll < 100 and time.time()-self.rep.last_tick < 45)
            self.observed_days={x for x in self.observed_days if x[1]==day_at()}
            self.observed_days.add(observed)
        # The plain-command compatibility clone has the same message_id;
        # SQLite deduplicates it. Edits and service events never enter this path.
        stamp = msg.date.timestamp()
        if day_at(stamp) != day_at() or stamp > time.time()+30:
            return
        text = (msg.text or msg.caption or '').strip()
        name = text.split(None,1)[0].lstrip('/').split('@',1)[0].lower() if text else ''
        is_command = text.startswith('/') or name in registered(self.r.app)
        if not is_command and (text or getattr(msg,'effective_attachment',None)):
            digest = hashlib.sha256(text.casefold().encode()).hexdigest() if text else ''
            key = (chat.id, user.id, digest)
            repeated = bool(text and time.monotonic()-self.recent_text.get(key,-100) < 30)
            if text:
                self.recent_text[key] = time.monotonic()
            if len(self.recent_text) > 2048:
                now = time.monotonic()
                self.recent_text = {k:v for k,v in self.recent_text.items() if now-v < 30}
            if not repeated:
                album = getattr(msg,'media_group_id',None)
                event = ('a:'+str(user.id)+':'+album) if album else ('m:'+str(msg.message_id))
                await self.db.call('count', chat.id, user.id, day_at(stamp), event)

    async def guard(self, update, context):
        chat, user = update.effective_chat, update.effective_user
        if not chat or not user or chat.type not in ('group','supergroup') or not self.r.allowed(chat.id):
            return
        name = self.r.command_name(update)
        if name in REMOVED and (getattr(update.effective_message,'text','') or '').startswith('/'):
            raise ApplicationHandlerStop
        callback = update.callback_query
        managed = (chat.id,user.id) in self.rep.managed
        safe_choice = callback and str(callback.data).startswith(('b64s:','b95:'))
        if not managed and ((name and name not in PUBLIC and name in registered(self.r.app)) or (callback and not safe_choice)):
            # A changed title or a pre-existing badge-only administrator must
            # not bypass old handlers that test only "is administrator".
            managed = minimal(await self.r.bot.get_chat_member(chat.id,user.id))
        if managed:
            allowed_callback = callback and str(callback.data).startswith(('b64s:','b95:','home:help','bc75:h:','mghelp:'))
            if callback and not allowed_callback:
                await callback.answer('this action requires a staff administrator', show_alert=True)
                raise ApplicationHandlerStop
            if name and name not in PUBLIC and name not in ('skip','remove'):
                if name in registered(self.r.app):
                    await self.say(update, 'This action requires a staff administrator.')
                    raise ApplicationHandlerStop
        elif not self.ready and name and name not in PUBLIC and name in registered(self.r.app):
            if name=='skip' and getattr(self.s.music.current,'requester',None)==user.id:
                return
            if user.id != self.r.owner:
                member = await self.r.bot.get_chat_member(chat.id,user.id)
                if str(member.status) != 'creator':
                    await self.say(update, 'Reputation state is unavailable. Staff actions are temporarily paused.')
                    raise ApplicationHandlerStop

    def keyboard(self, session):
        rows = [[InlineKeyboardButton(
            (str(i+1)+'. '+t['title']+' ('+duration(t['duration'])+', '+t['artist']+')')[:110],
            callback_data='b64s:'+session.token+':'+str(i), style='primary')]
            for i,t in enumerate(session.tracks)]
        rows.append([InlineKeyboardButton('Cancel',callback_data='b64s:'+session.token+':cancel',style='danger')])
        return InlineKeyboardMarkup(rows)

    async def picker(self, update, tracks, text='Choose your track.', message=None):
        session = self.search.session(update.effective_chat.id,update.effective_user.id,tracks)
        if message is None:
            session.message = await update.effective_message.reply_text(
                text,reply_markup=self.keyboard(session),do_quote=False)
        else:
            await message.edit_text(text,reply_markup=self.keyboard(session))
            session.message=message
        return session

    async def play(self, update, context):
        self.group(update,voice=True)
        query = ' '.join(context.args or []).strip()
        if not query or '://' in query or query.startswith('//'):
            return
        if len(query)>240 or '\x00' in query or '\n' in query:
            raise PublicError('provide an artist and song title, up to 240 characters')
        if not self.ready:
            raise PublicError('music selection is temporarily unavailable')
        if not self.r.rate(('search64',update.effective_chat.id,update.effective_user.id),1,4):
            raise PublicError('please wait a few seconds before starting another search')
        message=await update.effective_message.reply_text('Finding your track.',do_quote=False)
        await self.music.control.search_notice(update.effective_chat.id,update.effective_user.id,message)
        try:
            tracks=await self.search.find(query,self.s.music.media.max_duration)
            if not self.music.control.is_search_current(update.effective_chat.id,update.effective_user.id,message):
                raise ApplicationHandlerStop
            if len(tracks)==1:
                track=await self.search.resolve(tracks[0],update.effective_user.id,self.s.music.media.max_duration)
                await self.add_track(update,track,message=message)
            else:
                await self.picker(update,tracks,message=message)
        except ApplicationHandlerStop:
            raise
        except ValueError as exc:
            await message.edit_text(html.escape(str(exc)))
        except Exception as exc:
            self.r.index.capture('music.search',exc,update.effective_chat.id)
            await message.edit_text('Music search unavailable. Check queue before trying again.')
        raise ApplicationHandlerStop

    async def add_track(self, update, track, message=None):
        actual,position=await self.music.enqueue(track,update.effective_chat.id)
        text='Added to queue at position '+str(position)+': '+html.escape(track.title)+(
            ' ('+duration(track.duration)+', '+html.escape(track.source.lower())+').')
        if message is None:
            await self.say(update,text)
        else:
            await message.edit_text(text,reply_markup=None)
            await self.music.control.queue_notice(update.effective_chat.id,update.effective_user.id,actual,message)

    async def selected(self, update, context):
        q=update.callback_query
        _,token,choice=str(q.data).split(':',2)
        session=self.search.sessions.get(token)
        chat,user=update.effective_chat,update.effective_user
        if not session or not session.permitted(chat.id,user.id):
            await q.answer('this selection expired or belongs to another user',show_alert=True)
            raise ApplicationHandlerStop
        self.group(update,voice=True)
        async def acknowledge(text=None):
            try:
                await q.answer(text)
            except Exception as exc:
                self.r.index.capture('music.choice_ack',exc,chat.id)
        async with session.lock:
            if choice=='cancel' and session.state in ('pending','validating'):
                session.state='cancelled'
                self.music.task(acknowledge('search cancelled'),'behanc65_choice_ack')
                await q.edit_message_text('Music search cancelled.',reply_markup=None)
                raise ApplicationHandlerStop
            if session.state!='pending' or not choice.isdigit() or not 0<=int(choice)<len(session.tracks):
                await q.answer('this selection has already been handled',show_alert=True)
                raise ApplicationHandlerStop
            session.state='validating'
            session.expires=time.monotonic()+45
            # A slow callback acknowledgement must not hold the visible edit.
            self.music.task(acknowledge(),'behanc65_choice_ack')
            try:
                # Lookup and enqueue are strictly after the visible progress.
                await q.edit_message_text('Finding your track.',reply_markup=None)
            except Exception:
                session.state='failed'
                raise
        try:
            track=await self.search.resolve(session.tracks[int(choice)],user.id,self.s.music.media.max_duration)
        except Exception as exc:
            self.r.index.capture('music.selected_lookup',exc,chat.id)
            async with session.lock:
                if session.state=='validating' and session.permitted(chat.id,user.id):
                    session.state='pending'
                    await q.edit_message_text('Track unavailable. Choose another result.',reply_markup=self.keyboard(session))
            raise ApplicationHandlerStop
        async with session.lock:
            if session.state!='validating' or not session.permitted(chat.id,user.id):
                raise ApplicationHandlerStop
            session.state='committing'
            try:
                actual,position=await self.music.enqueue(track,chat.id)
            except Exception as exc:
                session.state='failed'
                self.r.index.capture('music.selected_enqueue',exc,chat.id)
                await q.edit_message_text('Queue update could not be confirmed. Check queue before trying again.',reply_markup=None)
                raise ApplicationHandlerStop
            session.state='done'
            await q.edit_message_text('Added to queue at position '+str(position)+': '+html.escape(track.title)+
                                      ' ('+duration(track.duration)+', '+html.escape(track.source.lower())+').',reply_markup=None)
            await self.music.control.queue_notice(chat.id,user.id,actual,q.message)
        raise ApplicationHandlerStop

    async def lyrics(self, update, context):
        await self.music.control.callback(update,context)
        raise ApplicationHandlerStop

    async def command(self, update, context):
        chat = self.group(update)
        user = update.effective_user
        name, args = (self.r.command_name(update), list(context.args or []))
        if name == 'skip':
            await self.music_command(update, name, args)
            raise ApplicationHandlerStop
        if not self.ready:
            raise PublicError('the update is starting. please try again shortly')
        if not self.r.rate(('utility64', chat.id, user.id, name), 1, 2):
            raise PublicError('please wait before repeating this command')
        if name == 'rep':
            if user.is_bot:
                raise PublicError('reputation is available to human members')
            if chat.type != 'supergroup':
                raise PublicError('administrator reputation requires a supergroup')
            if not await self.rep.enabled(chat.id):
                raise PublicError('reputation is paused in this group')
            if day_at(update.effective_message.date.timestamp()) != day_at():
                raise PublicError('this reputation request is from an earlier day')
            uid = await self.target(update, args)
            member = await self.r.commands.member(chat.id, uid)
            await self.r.commands.member(chat.id, user.id)
            if uid == user.id or member.user.is_bot or getattr(update.effective_message, 'sender_chat', None):
                raise PublicError('give reputation to another human member')
            accepted, points = await self.db.call('vote', chat.id, day_at(), user.id, uid, update.update_id)
            if not accepted:
                raise PublicError('you have already given your daily reputation point in this group')
            promoted = await self.rep.promote(chat.id, uid) if points >= 10 else False
            if not promoted:
                # The promotion service itself sends exactly one tagged success notice.
                if points < 10:
                    await self.say(update, f"User's reputation increased, {max(0, 10 - points)} points needed to acquire tag.")
                elif points == 10:
                    grant = await self.db.call('grant', chat.id, uid)
                    if grant and grant['state'] in ('active', 'manual'):
                        await self.say(update, f"User's reputation increased, {max(0, 10 - points)} points needed to acquire tag.")
                    else:
                        await self.say(update, f"User's reputation increased, {max(0, 10 - points)} points needed to acquire tag. Promotion pending.")
                else:
                    await self.say(update, f"User's reputation increased, {max(0, 10 - points)} points needed to acquire tag.")
        elif name == 'repstatus':
            uid = await self.target(update, args, self_default=True)
            points = await self.db.call('points', chat.id, uid)
            n = await self.db.call('daily', chat.id, uid, day_at())
            row = await self.db.call('grant', chat.id, uid)
            await self.say(update, str(points) + ' reputation points; ' + str(max(0, 10 - points)) + ' needed; ' + str(n) + '/100 valid messages today; status ' + (row['state'] if row else 'member') + '.')
        elif name == 'reppolicy':
            if not await self.staff(chat.id, user.id):
                raise PublicError('this action requires a staff administrator')
            if args and args[0] in ('on', 'off') and (len(args) == 1):
                await self.db.call('set_meta', 'rep_enabled:' + str(chat.id), '1' if args[0] == 'on' else '0')
                await self.db.call('coverage', chat.id, day_at(), False)
            elif args and args != ['status']:
                raise PublicError('use reppolicy on, off or status')
            await self.say(update, 'Reputation ' + ('enabled' if await self.rep.enabled(chat.id) else 'paused') + '; one point per member per day, ten points to qualify, one hundred valid messages per full day.')
        elif name == 'q':
            from .utilities import quote_photo
            msg = update.effective_message
            reply = msg.reply_to_message
            if reply is not None:
                text = (getattr(reply, 'text', None) or getattr(reply, 'caption', None) or '').strip()
                who = getattr(reply, 'from_user', None)
                sc = getattr(reply, 'sender_chat', None)
            else:
                text, who, sc = ' '.join(args).strip(), user, None
            if not text:
                raise PublicError('reply to a text message with /q, or write /q your text')
            author = (getattr(who, 'full_name', None) or getattr(sc, 'title', None) or 'User')
            handle = getattr(who, 'username', None) or getattr(sc, 'username', None)
            avatar = None
            if who is not None:
                try:
                    photos = await self.r.bot.get_user_profile_photos(who.id, limit=1)
                    if photos and photos.photos:
                        sizes = photos.photos[0]
                        pick = next((p for p in sizes if p.width >= 160), sizes[-1])
                        tg_file = await self.r.bot.get_file(pick.file_id)
                        avatar = bytes(await tg_file.download_as_bytearray())
                except Exception:
                    avatar = None
            try:
                data = await asyncio.to_thread(quote_photo, text, author, handle, avatar)
            except ValueError as exc:
                raise PublicError(str(exc)) from None
            await self.r.bot.send_photo(chat.id, io.BytesIO(data))
        else:
            await self.music_command(update, name, args)
        raise ApplicationHandlerStop

    async def music_command(self, update, name, args):
        chat,user=self.group(update,voice=True),update.effective_user
        m=self.s.music
        if name=='remove':
            if len(args)!=1 or not args[0].isdigit() or not 1<=int(args[0])<=len(m.queue):
                raise PublicError('use remove 1 for the first pending track')
            index=int(args[0])-1
            staff=await self.staff(chat.id,user.id)
            async with m.lock:
                if index>=len(m.queue):
                    raise PublicError('the queue changed. check queue and try again')
                track=m.queue[index]
                if track.requester!=user.id and not staff:
                    raise PublicError('you can remove only your own pending tracks')
                del m.queue[index]
            await self.say(update,'Removed from queue: '+html.escape(track.title)+'.')
            return
        track=m.current
        if not track:
            raise PublicError('there is no active track')
        if name=='skip':
            if track.requester!=user.id and not await self.staff(chat.id,user.id):
                raise PublicError('only the requester or a staff administrator can skip this track')
            await m.skip()
            await self.say(update,'Skipping the current track.')

    async def worker(self):
        while not self.closed:
            await asyncio.sleep(15)
            try:
                await self.rep.tick()
                self.music.pins.schedule_tick()
                for session in self.search.prune():
                    if session.message and self.r.allowed(session.chat):
                        try:
                            await session.message.edit_reply_markup(reply_markup=None)
                        except Exception as exc:
                            self.r.index.capture('music.selection_expiry',exc,session.chat)
            except Exception as exc:
                self.r.index.capture('rep.worker',exc)

    def install_transport(self):
        cls, original = type(self.r.bot), type(self.r.bot)._do_post
        @functools.wraps(original)
        async def post(bot, endpoint, data, *args, **kwargs):
            if bot is self.r.bot and endpoint=='setMyCommands':
                data=filtered_command_data(data)
            try:
                result = await original(bot,endpoint,data,*args,**kwargs)
            except BaseException:
                if bot is self.r.bot and endpoint == 'getUpdates':
                    self.rep.poll_failed = True
                    self.rep.broken_days.add(day_at())
                    if self.rep.last_poll:
                        self.rep.broken_days.add(day_at(self.rep.last_poll))
                raise
            if bot is self.r.bot and endpoint == 'getUpdates':
                if self.rep.last_poll and time.time()-self.rep.last_poll >= 100:
                    self.rep.broken_days.update((day_at(self.rep.last_poll),day_at()))
                self.rep.last_poll = time.time()
                self.rep.poll_failed = False
            return result
        cls._do_post = post
        self.transport = (cls,original,post)

    async def start(self):
        try:
            await self.music.pins.start()
        except Exception as exc:
            self.r.index.capture('music.pin_startup',exc,self.s.music.chat_id)
        try:
            await self.db.call('open')
            await self.rep.start()
            self.ready = True
            if getattr(self, 'ops86', None):
                self.ops86.start()
            self.task = asyncio.create_task(self.worker(),name='behanc64_reputation')
            if callable(getattr(self.r,'publish_group',None)):
                async def refresh_menu():
                    try:
                        await self.r.publish_group(self.s.music.chat_id)
                    except Exception as error:
                        self.r.index.capture('commands.refresh',error,self.s.music.chat_id)
                self.menu_task=asyncio.create_task(refresh_menu(),name='behanc65_menu_refresh')
        except Exception as exc:
            self.r.index.capture('rep.startup',exc)

    async def close(self):
        self.closed = True
        if getattr(self, 'ops86', None):
            await self.ops86.close()
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
        if self.menu_task:
            self.menu_task.cancel()
            await asyncio.gather(self.menu_task,return_exceptions=True)
        await self.search.close()
        await self.music.close()
        if self.transport:
            cls,before,after = self.transport
            if cls._do_post is after:
                cls._do_post = before
        await self.db.call('close')


def install(runtime):
    if getattr(runtime,'upgrade64',None):
        return runtime.upgrade64
    obj = Runtime(runtime)
    runtime.upgrade64 = obj
    retire_handlers(runtime.app)
    obj.music.integrate()
    # BEHANC_OPS86_INTEGRATION | bounded music queue and safe maintenance.
    from ..behanc_ops_v62886 import Ops86
    obj.ops86 = Ops86(obj)
    obj.install_transport()
    for name in REMOVED:
        DESCRIPTIONS.pop(name,None)
    DESCRIPTIONS.update(DESCS)
    from ..behanc_v62862 import runtime as base_runtime, capabilities, commands as base_commands
    for module in (base_runtime,capabilities,base_commands):
        module.ADMIN = module.ADMIN | frozenset({'reppolicy'})
    base_commands.VERSION = '6.28.65'
    try:
        from ..final_core_v62775 import menus
        menus.MEMBER = tuple(n for n in dict.fromkeys((*menus.MEMBER,*(n for n in DESCS if n!='reppolicy'))) if n not in REMOVED)
        menus.ADMIN = tuple(n for n in dict.fromkeys((*menus.ADMIN,'reppolicy')) if n not in REMOVED)
        menus.SENSITIVE = (frozenset(menus.SENSITIVE)-REMOVED) | frozenset({'reppolicy'})
        for name in REMOVED:
            menus.DESCRIPTIONS.pop(name,None)
        for name,desc in DESCS.items():
            menus.DESCRIPTIONS[name] = (desc,desc)
    except ImportError:
        pass
    for h,g in (
        (TypeHandler(__import__('telegram').Update,obj.observe),-1_000_003),
        (TypeHandler(__import__('telegram').Update,obj.guard),-1_000_002),
        (CommandHandler('play',obj.ops86.wrap_play(obj.play)),-999_950),
        (CommandHandler((*DESCS,'skip'),obj.command),-999_950),
        (CallbackQueryHandler(obj.selected,pattern=r'^b64s:[0-9a-f]{16}:(?:[0-5]|cancel)$'),-999_950),
        (CallbackQueryHandler(obj.lyrics,pattern=r'^b95:(?:l|t):[0-9a-f]{12}$'),-999_950),
    ):
        runtime.app.add_handler(h,group=g)
        runtime.wrap_handler(h)
        obj.handlers.append((h,g))
    from .mix107 import install as _install_mix107
    from .routing107 import install as _install_router107
    _install_mix107(obj)
    _install_router107(runtime.app, runtime.s)
    from .afk108 import install as _install_afk108
    _install_afk108(runtime.app, runtime.s)
    from .rep101 import install as _rep101_install
    _rep101_install(obj)
    # BEHANC_VIDEO_MIX_62915 - no additional /mix command
    from .mix115 import install as _install_mix115
    _install_mix115(obj)
    # MG47_PLAY_EPOCH: single group-isolation pre-handler; no duplicate play callback
    from ..play_epoch_v629473 import install as _install_epoch473
    _install_epoch473(obj)
    # BEHANC_OPTIMIZER_62948: no second polling, one bounded janitor and command retirement.
    from ..behanc_optimizer_v62948.maintenance import install as _install_maintenance48
    _install_maintenance48(obj)
    # BEHANC_SECURITY_GATE_62949: strict command admission, ban ACL, generator reply routing
    from ..behanc_guard_v62949.runtime import install as _guard49_install
    _guard49_install(obj)
    # BEHANC_RETENTION_62950: attach reliable /delc media retention
    from ..behanc_media_retention_v62950.runtime import install as _retention50_install
    _retention50_install(obj)
    # BEHANC_CLEAR_62953; no separate polling or rollback engine
    from ..behanc_clear_v62953.runtime import install as _install_clear53
    _install_clear53(obj)
    return obj
