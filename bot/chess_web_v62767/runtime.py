"""Official PTB + aiohttp Chess Mini App integration for BEHANC."""
from __future__ import annotations
from bot.mg108_chess_diag import describe_failure as _mg108_chess_failure
import asyncio
import html
import json
import logging
import re
import secrets
import time
from collections import defaultdict
from io import BytesIO
from pathlib import Path
from aiohttp import ClientSession, ClientTimeout
import aiosqlite
import chess
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup, LinkPreviewOptions, WebAppInfo
from telegram.ext import ApplicationHandlerStop, CommandHandler
from telegram.error import TelegramError
from .core import fresh, snapshot, move, engine_reply, undo
from .web import WebChess
from .notices_v62771 import ChessNotices

LOG=logging.getLogger('media_guard.chess_web62767')
TTL=2*86400
ELO_START=1200;ELO_K=32

def public_player_name(user):
    """Names are only accepted from Telegram update objects or validated initData."""
    if isinstance(user,dict):
        first=str(user.get('first_name') or '').strip()
        last=str(user.get('last_name') or '').strip()
        username=str(user.get('username') or '').strip()
        name=' '.join(x for x in (first,last) if x) or (('@'+username) if username else '')
    else:
        name=str(getattr(user,'full_name','') or getattr(user,'first_name','')).strip()
    name=re.sub(r'[\x00-\x1f\x7f\u202a-\u202e]','',name).strip()
    return (name[:48] or 'Telegram player')


class _Replay(Exception):
    pass


class Store:
    def __init__(self,path):self.path=Path(path);self.db=None;self.lock=asyncio.Lock()
    async def ready(self):
        if self.db:return
        async with self.lock:
            if self.db:return
            self.path.parent.mkdir(parents=True,exist_ok=True)
            if self.path.is_symlink():raise RuntimeError('Invalid database path')
            conn=await aiosqlite.connect(str(self.path),timeout=12)
            await conn.execute('PRAGMA busy_timeout=8000')
            await conn.execute('PRAGMA journal_mode=WAL')
            await conn.execute('CREATE TABLE IF NOT EXISTS mini_chess (room TEXT PRIMARY KEY, chat INTEGER NOT NULL, owner INTEGER NOT NULL, updated REAL NOT NULL, expiry REAL NOT NULL, state TEXT NOT NULL)')
            await conn.execute('CREATE INDEX IF NOT EXISTS mini_chess_owner ON mini_chess(chat,owner,expiry)')
            # Elo per user per group (migration: created on first open).
            await conn.execute('CREATE TABLE IF NOT EXISTS mini_chess_rating (chat INTEGER NOT NULL, user INTEGER NOT NULL, rating INTEGER NOT NULL DEFAULT 1200, games INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL DEFAULT 0, PRIMARY KEY(chat,user))')
            await conn.commit();self.db=conn
    async def get(self,room):
        await self.ready()
        async with self.db.execute('SELECT state,expiry FROM mini_chess WHERE room=?',(room,)) as cur: row=await cur.fetchone()
        if row is None or row[1]<time.time():return None
        return json.loads(row[0])
    async def insert(self,s):
        await self.ready();now=time.time()
        await self.db.execute('INSERT INTO mini_chess VALUES(?,?,?,?,?,?)',(s['id'],s['chat_id'],s['owner_id'],now,now+TTL,json.dumps(s,separators=(',',':'))))
        await self.db.commit()
    async def save(self,s):
        await self.ready();now=time.time()
        await self.db.execute('UPDATE mini_chess SET state=?, updated=?, expiry=? WHERE room=?',(json.dumps(s,separators=(',',':')),now,now+TTL,s['id']))
        await self.db.commit()
    async def count(self,chat,owner):
        await self.ready()
        async with self.db.execute('SELECT state FROM mini_chess WHERE chat=? AND owner=? AND expiry>?',(chat,owner,time.time())) as cur:
            rows=await cur.fetchall()
        return sum(1 for row in rows if not json.loads(row[0]).get('result'))
    async def rating(self,chat,user):
        if not isinstance(user,int) or user<=0:return None
        await self.ready()
        async with self.db.execute('SELECT rating FROM mini_chess_rating WHERE chat=? AND user=?',(chat,user)) as cur:
            row=await cur.fetchone()
        return row[0] if row else ELO_START
    async def rate(self,chat,white,black,score):
        """Standard Elo, K=32. score = white's result (1, .5, 0). Returns (dw, db)."""
        rw=await self.rating(chat,white);rb=await self.rating(chat,black)
        exp=1/(1+10**((rb-rw)/400))
        dw=round(ELO_K*(score-exp));db=-dw
        now=time.time()
        for uid,new in ((white,rw+dw),(black,rb+db)):
            await self.db.execute('INSERT INTO mini_chess_rating(chat,user,rating,games,updated) VALUES(?,?,?,1,?) '
                'ON CONFLICT(chat,user) DO UPDATE SET rating=excluded.rating, games=games+1, updated=excluded.updated',(chat,uid,new,now))
        return dw,db
    async def top(self,chat,limit=10):
        await self.ready()
        async with self.db.execute('SELECT user,rating,games FROM mini_chess_rating WHERE chat=? AND games>0 ORDER BY rating DESC, games DESC LIMIT ?',(chat,limit)) as cur:
            return await cur.fetchall()
    async def close(self):
        if self.db:await self.db.close();self.db=None

class ChessMini:
    def __init__(self,app,service):
        self.app=app;self.bot=app.bot;self.service=service
        self.store=Store(Path(service.config.data_dir)/'behanc_chess_mini_v62767.sqlite3')
        self.web=WebChess(self);self.locks=defaultdict(asyncio.Lock)
        self._telegraph=None;self._telegraph_host=None
        self.notices=ChessNotices(self)
        self._warmup_task=None
        self._preview_tasks=set()
    async def allowed(self,chat):
        mg=getattr(self.service,'multigroup',None)
        if mg and not mg.is_allowed(chat):raise PermissionError('This group is not authorized.')
        record=await self.service.db.group(chat)
        if record is not None and (not record['active'] or not record['games_enabled']):
            raise PermissionError('Games are disabled in this group.')
        if record is None and mg is None:raise PermissionError('This group is not registered.')
    def deep_link(self,room):
        username=self.bot.username
        if not username:raise RuntimeError('Bot username unavailable')
        return f'https://t.me/{username}?start=chess_{room}'
    def open_button(self,room,text='Open chess'):
        return InlineKeyboardMarkup([[Button(text,url=self.deep_link(room),style='success')]])
    def app_button(self,room):
        url=f'{self.web.url}/?room={room}'
        return InlineKeyboardMarkup([[Button('Open',web_app=WebAppInfo(url=url),style='success')],
                                     [Button('Refresh link',url=self.deep_link(room),style='primary')]])
    async def telegraph(self):
        """Create a best-effort Telegraph preview, no tokens or credentials."""
        if self._telegraph and self._telegraph_host==self.web.url:return self._telegraph
        payload={'title':'chess','author_name':'chess', 'return_content':'false',
                 'content':json.dumps([{'tag':'figure','children':[{'tag':'img','attrs':{'src':self.web.url+'/banner.png'}}]},
                                        {'tag':'p','children':['open chess using the button in telegram.']}])}
        try:
            async with ClientSession(timeout=ClientTimeout(total=5)) as session:
                async with session.post('https://api.telegra.ph/createPage',data=payload) as response:
                    result=await response.json()
            address=result.get('result',{}).get('url') if result.get('ok') else None
            if address and address.startswith('https://telegra.ph/'):
                self._telegraph=address;self._telegraph_host=self.web.url;return address
        except Exception as exc:LOG.warning('Chess Telegraph preview unavailable: %s',type(exc).__name__)
        return None
    def schedule_warmup(self):
        """Prewarm HTTPS/Telegraph without delaying a Telegram command."""
        if self._warmup_task and not self._warmup_task.done():return self._warmup_task
        self._warmup_task=asyncio.create_task(self._warm_public(),name='chess-https-warmup')
        return self._warmup_task

    async def _warm_public(self):
        try:
            await self.web.ensure()
            await self.telegraph()
        except Exception as exc:
            LOG.warning("MG108 CHESS HTTPS | Mini Chess HTTPS prewarm unavailable | %s", _mg108_chess_failure(exc))

    async def warmup_job(self,context):
        self.schedule_warmup()
        await self.notices.flush_due()

    async def update_preview_later(self,room,message_id,caption):
        """Best-effort visual enhancement of the same invite, never a second message."""
        try:
            task=self.schedule_warmup()
            await asyncio.wait_for(asyncio.shield(task),timeout=40)
            page=self._telegraph if self._telegraph_host==self.web.url else None
            if not page and self.web.state!='ready':return
            current=await self.notices.current(room)
            if not current or current['message_id']!=message_id:return
            if page:
                text='<a href="'+html.escape(page,quote=True)+'">\u2063</a>'+caption
                preview=LinkPreviewOptions(url=page,show_above_text=True,prefer_large_media=True)
            else:
                text=caption;preview=LinkPreviewOptions(is_disabled=True)
            await self.bot.edit_message_text(text,chat_id=current['chat_id'],message_id=message_id,
                parse_mode='HTML',reply_markup=self.open_button(room),link_preview_options=preview)
        except (asyncio.CancelledError,):raise
        except Exception as exc:
            LOG.debug('Chess preview enrichment skipped: %s',type(exc).__name__)

    async def command(self,update,context):
        chat=update.effective_chat;msg=update.effective_message;user=update.effective_user
        if not chat or not msg or not user or msg.sender_chat:return
        if chat.type=='private':
            # web_app buttons only work in private chats: open straight into a fresh match here is not
            # supported (games belong to a group), so explain and show the live status.
            self.schedule_warmup()
            await self.bot.send_message(chat.id,'chess is played in groups\n\nsend /chess in a group and tap Open on the invitation\n'+self.web.status_text())
            raise ApplicationHandlerStop
        if chat.type not in ('group','supergroup'):return
        try:
            await self.allowed(chat.id)
            count=await self.store.count(chat.id,user.id)
            if count>=6:raise ValueError('Finish your existing chess games before creating another.')
            self.schedule_warmup()
            target=getattr(msg.reply_to_message,'from_user',None) if msg.reply_to_message else None
            target_id=target.id if target and not target.is_bot and target.id!=user.id else None
            room=secrets.token_hex(8)
            s=fresh(user.id,room,chat.id,msg.message_thread_id,target_id,
                    owner_name=public_player_name(user),
                    target_name=public_player_name(target) if target_id else None)
            # A direct reply to another member is a PvP invitation from the outset.
            # The invitee must see Accept Challenge on the FIRST page load.
            if target_id:
                s['mode']='pvp';s['version']=1
            await self.store.insert(s)
            # Never wait for Cloudflare or Telegraph in the group command path.
            page=self._telegraph if self._telegraph_host==self.web.url else None
            caption='A new chess match is ready. Open the invitation to play.'
            if target_id:
                caption=(f'{html.escape(public_player_name(user))} challenged '
                         f'<a href="tg://user?id={target_id}">{html.escape(public_player_name(target))}</a>. '
                         'Open chess to accept the invitation.')
            # Never silent: if the tunnel is not up, say so (the preview edit later removes this note).
            note=('' if self.web.state=='ready' else '\n'+html.escape(self.web.status_text())+' Tap Open again in a moment.')
            rendered=('<a href="'+html.escape(page,quote=True)+'">\u2063</a>'+caption+note) if page else caption+note
            args=dict(parse_mode='HTML',reply_markup=self.open_button(room),message_thread_id=msg.message_thread_id)
            if page:args['link_preview_options']=LinkPreviewOptions(url=page,show_above_text=True,prefer_large_media=True)
            posted=await self.bot.send_message(chat.id,rendered,**args)
            await self.notices.record_initial(s,posted.message_id)
            if not page:
                preview_task=asyncio.create_task(self.update_preview_later(room,posted.message_id,caption),name='chess-preview-'+room)
                self._preview_tasks.add(preview_task)
                preview_task.add_done_callback(self._preview_tasks.discard)
            LOG.info('Mini Chess lobby created | group=%s room=%s',chat.id,room)
        except Exception as exc:
            LOG.warning('Mini Chess command failed: %s',type(exc).__name__,exc_info=True)
            message=('Chess is temporarily unavailable. '+self.web.status_text()) if isinstance(exc,RuntimeError) else str(exc)
            await self.bot.send_message(chat.id,message[:350],message_thread_id=msg.message_thread_id)
        raise ApplicationHandlerStop
    async def start_private(self,update,context):
        chat=update.effective_chat;user=update.effective_user
        if not chat or chat.type!='private' or not user:return
        args=context.args or []
        if not args or not args[0].startswith('chess_'):return
        room=args[0][6:]
        if len(room)!=16 or any(ch not in '0123456789abcdef' for ch in room):return
        s=await self.store.get(room)
        if s is None:
            await self.bot.send_message(chat.id,'this chess invitation has expired\n\nuse a new group invitation')
            raise ApplicationHandlerStop
        try:await self.web.ensure()
        except Exception:
            await self.bot.send_message(chat.id,'chess is temporarily unavailable '+self.web.status_text()+' tap Retry in a moment',reply_markup=InlineKeyboardMarkup([[Button('Retry',url=self.deep_link(room),style='primary')]]))
            raise ApplicationHandlerStop
        await self.bot.send_message(chat.id,'chess is ready\n\nplay against a member or the engine',
                   reply_markup=self.app_button(room))
        raise ApplicationHandlerStop
    async def _view(self,s):
        view=snapshot(s)
        view['draw_by']=s.get('draw_by');view['rating_delta']=s.get('rating_delta')
        for side in ('white','black'):
            try:view[side+'_rating']=await self.store.rating(s['chat_id'],s.get(side+'_id'))
            except Exception:view[side+'_rating']=None
        return view
    async def action(self,method,room,uid,body,user=None):
        try:return await self._action(method,room,uid,body,user)
        except _Replay:
            # Same move id retried after a lost reply: answer with the current state.
            return await self._action('state',room,uid,{},user)
    async def _action(self,method,room,uid,body,user=None):
        notifications=[]
        async with self.locks[room]:
            s=await self.store.get(room)
            if not s:raise ValueError('Game not found or expired')
            if method!='state':await self.allowed(s['chat_id'])
            # Update display labels only from Telegram-signed initData.
            if user is not None and uid==s.get('white_id'):
                s['white_name']=public_player_name(user)
            if user is not None and uid==s.get('black_id') and uid!=-1:
                s['black_name']=public_player_name(user)
            if method=='state':
                if s['mode']=='pvp' and s['black_id'] is None:pass
                elif uid not in (s['owner_id'],s['black_id']):raise PermissionError('Private game')
                view=await self._view(s)
                view['viewer_id']=uid
                view['can_accept']=(s['mode']=='pvp' and s.get('black_id') is None
                    and uid!=s['owner_id'] and (not s.get('target_id') or uid==s['target_id']))
                return view
            if method=='create':
                if uid!=s['owner_id'] or s['mode']!='select':raise PermissionError('Only the creator can choose the mode')
                mode=body.get('mode')
                if mode not in ('pvp','engine'):raise ValueError('Invalid game mode')
                s['mode']=mode;s['version']+=1
                if mode=='engine':s['black_id']=-1;s['black_name']='Engine'
                else:
                    # Telegram cannot resolve arbitrary usernames with Bot API. A reply to the challenged user provides verified ID.
                    whom=(f'<a href="tg://user?id={s["target_id"]}">Invited player</a>' if s['target_id'] else 'any group member')
                    notifications.append((s,f'{whom}, a chess challenge is waiting. accept it inside the mini app.'))
            elif method=='accept':
                if s['mode']!='pvp' or s['black_id'] is not None or uid==s['owner_id']:
                    raise PermissionError('Challenge unavailable')
                if s['target_id'] and uid!=s['target_id']:raise PermissionError('This invitation is for another player')
                s['black_id']=uid;s['black_name']=public_player_name(user) if user else f'Player {uid}';s['version']+=1
                notifications.append((s,f'{html.escape(s["white_name"])} vs {html.escape(s["black_name"])}. challenge accepted. white moves first.'))
            else:
                if s['mode']=='select' or s['result']:raise ValueError('Game is not active')
                expected=body.get('version')
                mid=body.get('mid')
                replay=(method=='move' and isinstance(mid,str) and mid and s.get('mids',{}).get(str(uid))==mid)
                if not replay and (type(expected)!=int or expected!=s['version']):raise ValueError('Game updated. Refresh and try again.')
                if uid not in (s['white_id'],s['black_id']) or uid==-1:raise PermissionError('Only players can act')
                if method=='move':
                    mid=body.get('mid')
                    if isinstance(mid,str) and mid and s.get('mids',{}).get(str(uid))==mid:
                        raise _Replay()
                    if s.get('undo_by'):raise ValueError('Resolve the pending undo request first')
                    if s['mode']=='pvp' and not s['black_id']:raise ValueError('Waiting for opponent')
                    uci=body.get('uci','')
                    if not isinstance(uci,str) or len(uci) not in (4,5):raise ValueError('Invalid move')
                    move(s,uci,uid);s['draw_by']=None
                    if isinstance(mid,str) and 0<len(mid)<=40:s.setdefault('mids',{})[str(uid)]=mid
                    if s['mode']=='engine' and not s['result']:
                        # Bounded CPU work executed away from Telegram polling.
                        await asyncio.to_thread(engine_reply,s)
                elif method=='undo':
                    if not s['moves']:raise ValueError('No moves yet')
                    if s['mode']=='engine':
                        if uid!=s['white_id']:raise PermissionError('Only human player can undo')
                        undo(s,2)
                    else:
                        if s.get('undo_by'):raise ValueError('Undo request already pending')
                        s['undo_by']=uid;s['version']+=1
                elif method=='undo_answer':
                    if s['mode']!='pvp' or not s.get('undo_by') or uid==s['undo_by']:
                        raise PermissionError('Only opponent can answer')
                    if body.get('accept') is True:undo(s,1)
                    else:s['undo_by']=None;s['version']+=1
                elif method=='draw':
                    if s['mode']!='pvp':raise ValueError('Draw offers are for player games')
                    if s.get('draw_by') and s['draw_by']!=uid:s['result']='1/2-1/2'
                    elif s.get('draw_by')==uid:raise ValueError('Draw already offered')
                    else:s['draw_by']=uid
                    s['version']+=1
                elif method=='draw_answer':
                    if not s.get('draw_by') or uid==s['draw_by']:raise PermissionError('Only opponent can answer')
                    if body.get('accept') is True:s['result']='1/2-1/2'
                    s['draw_by']=None;s['version']+=1
                elif method=='resign':
                    s['result']='0-1' if uid==s['white_id'] else '1-0';s['version']+=1
                else:raise ValueError('Unsupported action')
            # Persist first. Never publish a winner based on an uncommitted move.
            if (s.get('result') and not s.get('rated') and s['mode']=='pvp'
                    and isinstance(s.get('black_id'),int) and s['black_id']>0 and s['white_id']!=s['black_id']):
                score={'1-0':1.0,'0-1':0.0}.get(s['result'],0.5)
                dw,db=await self.store.rate(s['chat_id'],s['white_id'],s['black_id'],score)
                s['rated']=True;s['rating_delta']={'white':dw,'black':db}
            if s.get('result') and not s.get('result_announced'):
                result_view=snapshot(s)
                winner=html.escape(result_view['winner'] or 'Unknown')
                winning_uid=(s['white_id'] if s['result']=='1-0' else s['black_id'] if s['result']=='0-1' else None)
                if isinstance(winning_uid,int) and winning_uid>0:
                    winner=f'<a href="tg://user?id={winning_uid}">{winner}</a>'
                if s['result']=='1/2-1/2':
                    text='draw · ½–½. no winner.'
                else:
                    text=f'winner: <b>{winner}</b> · {html.escape(s["result"])}'
                notifications.append((s,text))
                s['result_announced']=True
            await self.store.save(s)
            outcome=await self._view(s)
            outcome['viewer_id']=uid
            outcome['can_accept']=(s['mode']=='pvp' and s.get('black_id') is None and
                uid!=s['owner_id'] and (not s.get('target_id') or uid==s['target_id']))
        # Persistent, per-room notice outbox: users never wait for Telegram send/delete.
        for game,text in notifications:
            try:await self.notices.enqueue(game,text)
            except Exception:LOG.exception('Chess notice queue unavailable | room=%s',room)
        return outcome
    async def css(self,update,context):
        """/css: top-10 rating card for this group."""
        chat=update.effective_chat;msg=update.effective_message
        if not chat or not msg or chat.type not in ('group','supergroup'):return
        rows=await self.store.top(chat.id)
        from bot.profile_photos_v62842 import user_photo
        async def one(uid,rating,games):
            name=username=None;photo=None
            try:
                m=await asyncio.wait_for(self.bot.get_chat_member(chat.id,uid),4)
                name=m.user.full_name;username=m.user.username
            except Exception:pass
            try:photo=await asyncio.wait_for(user_photo(self.service,uid),5)
            except Exception:pass
            return dict(name=name or 'deleted account',username=username,rating=rating,games=games,avatar=photo)
        items=await asyncio.gather(*(one(*r) for r in rows))
        from bot.ui.chess_card import chess_top10
        raw=await asyncio.to_thread(chess_top10,items)
        # Explicit timeouts: the default 5 s write window is too short for a 250 KB upload from the tablet.
        await msg.reply_photo(BytesIO(raw),read_timeout=60,write_timeout=60,connect_timeout=20,pool_timeout=20)
        raise ApplicationHandlerStop
    async def close(self):
        if self._warmup_task and not self._warmup_task.done():
            self._warmup_task.cancel()
            await asyncio.gather(self._warmup_task,return_exceptions=True)
        for task in list(self._preview_tasks):task.cancel()
        if self._preview_tasks:await asyncio.gather(*self._preview_tasks,return_exceptions=True)
        await self.notices.close()
        await self.web.close()
        await self.store.close()

def install(app,service):
    feature=ChessMini(app,service)
    service.chess_web_v62767=feature
    app.add_handler(CommandHandler('chess',feature.command),group=-1)
    app.add_handler(CommandHandler('css',feature.css),group=-1)
    app.add_handler(CommandHandler('start',feature.start_private),group=-1)
    # JobQueue is part of the existing Application, never a second poller.
    try:
        if app.job_queue:
            app.job_queue.run_once(feature.warmup_job,when=2,name='chess-https-prewarm-v62771', job_kwargs={'misfire_grace_time': 30, 'coalesce': True, 'max_instances': 1})
            # Keeps the tunnel alive: re-verifies the URL and relaunches after a drop.
            app.job_queue.run_repeating(feature.warmup_job,interval=120,first=60,name='chess-https-keepalive',job_kwargs={'misfire_grace_time':60,'coalesce':True,'max_instances':1})
            app.job_queue.run_repeating(feature.notices.tick,interval=40,first=20,name='chess-notice-maintenance-v62771')
    except Exception as exc:
        LOG.warning('Chess background prewarm scheduling failed: %s',type(exc).__name__)
    LOG.info('BEHANC Mini Chess registered | no MTProto changes | nonblocking HTTPS warmup')
    return feature
