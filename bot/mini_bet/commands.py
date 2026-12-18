"""Mini App-only betting interface: /bet and /betstats, plus quiet outbox sender."""
from __future__ import annotations
import asyncio
import html
import logging
import os
import re
import time
from telegram import BotCommand, BotCommandScopeDefault, BotCommandScopeAllGroupChats, BotCommandScopeAllChatAdministrators, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError, BadRequest
from telegram.ext import CommandHandler, MessageHandler, filters
from .engine import Engine, ArenaError
from .links import LinkRegistry
from .delivery_v2819 import run_delivery  # MG_BET_GAMEPLAY_62819
from telegram import WebAppInfo
from telegram.ext import ApplicationHandlerStop

LOG=logging.getLogger('media_guard.mini_bet')

def _name(value):return html.escape(str(value or 'Participante')[:60])

class MiniBetCommands:
    def __init__(self,service):
        self.s=service
        self.engine=Engine(service.config.data_dir/'bot.db')
        self.dm_links=None
        self._sync_task=None
        self._seen={}

    # MG_MINI_CHESS_BRIDGE_62817: one server, one tunnel (Chess).
    async def open(self):
        await asyncio.to_thread(self.engine.init)
        self.dm_links=LinkRegistry(self.s.config.data_dir/'mini_bet_dm.sqlite3')
        await asyncio.to_thread(self.dm_links.init)
        self._sync_task=asyncio.create_task(self.https_sync_loop(),name='mini-bet-chess-url-sync')
        LOG.info('Mini Bet ready via Chess HTTPS: port 18467; no separate server on 8787')

    async def close(self):
        task=getattr(self,'_sync_task',None)
        if task:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            self._sync_task=None

    def install(self,app):
        app.add_handler(CommandHandler('bet',self._guard(self.bet)))
        app.add_handler(CommandHandler('betstats',self._guard(self.stats)))
        app.add_handler(CommandHandler('start',self.start_private),group=-2)
        app.add_handler(CommandHandler('perf',self._guard(self.performance)))
        app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.COMMAND,
                                       self._guard(self.remember)),group=3)

    def _guard(self,func):
        async def wrapper(update,context):
            try:return await func(update,context)
            except (ArenaError,ValueError,PermissionError) as exc:
                if update.effective_message:await self.s.bot.send_message(update.effective_chat.id,str(exc)[:200])
            except asyncio.CancelledError:raise
            except Exception as exc:
                LOG.exception('Mini Bet handler %s failed',func.__name__)
                if getattr(self.s,'errors',None):
                    try:await self.s.errors.record('mini_bet_'+func.__name__,exc,update.effective_chat.id)
                    except Exception:__import__('bot.behanc_v62862.reporting', fromlist=('swallowed',)).swallowed('bot/mini_bet/commands.py:63')
        return wrapper

    async def _check_group(self,update):
        chat,user,msg=update.effective_chat,update.effective_user,update.effective_message
        if not chat or chat.type not in ('group','supergroup') or not user or user.is_bot or msg.sender_chat:
            raise ArenaError('Disponível Apenas Em Grupos.')
        await self.s.games.available(chat.id)
        return chat,user,msg

    async def _target(self,chat,user,msg,args):
        if len(args)>1:raise ArenaError('Use /bet @username.')
        if args:
            username=args[0].lstrip('@')
            if not args[0].startswith('@') or not re.fullmatch('[A-Za-z0-9_]{5,32}',username):
                raise ArenaError('Use /bet @username.')
            cached=await asyncio.to_thread(self.engine.resolve,chat.id,username)
            if not cached:raise ArenaError('Usuário Desconhecido. Responda A Uma Mensagem Dele Com /bet.')
            try:
                member=await asyncio.wait_for(self.s.bot.get_chat_member(chat.id,cached['user_id']),timeout=9)
            except TelegramError:raise ArenaError('Não Foi Possível Confirmar O Participante.') from None
            target=getattr(member,'user',None)
            if not target or (target.username or '').lower()!=username.lower() or member.status in ('left','kicked'):
                raise ArenaError('Usuário Não Está Disponível Neste Grupo.')
        elif getattr(msg,'reply_to_message',None):
            target=msg.reply_to_message.from_user
        else:raise ArenaError('Use /bet @username Ou Responda A Uma Mensagem.')
        if not target or target.is_bot or target.id==user.id:
            raise ArenaError('Selecione Outro Participante.')
        return target

    async def bet(self,update,context):
        chat,user,msg=await self._check_group(update)
        chess=getattr(self.s,'chess_web_v62767',None)
        if chess is None or not getattr(chess,'web',None):
            raise ArenaError('Mini Chess HTTPS Indisponível. Consulte O Log.')
        chess.schedule_warmup()
        botname=self.s.bot.username
        if not botname:raise ArenaError('Bot Sem Username Público.')
        target=await self._target(chat,user,msg,list(context.args or []))
        mid=await asyncio.to_thread(self.engine.invite,chat.id,user.id,target.id,
                                    user.full_name,target.full_name,getattr(msg,'message_thread_id',None))
        deep=f'https://t.me/{botname}?start=bet_{mid}'
        content=f'<b>Partida</b>\n{_name(user.full_name)} × {_name(target.full_name)}'
        try:
            sent=await self.s.bot.send_message(chat.id,content,parse_mode='HTML',
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('Abrir Jogo',url=deep)]]),
                message_thread_id=getattr(msg,'message_thread_id',None))
            await asyncio.to_thread(self.engine.bind_message,mid,sent.message_id)
        except BaseException:
            try:await asyncio.to_thread(self.engine.close_invite,mid,user.id,'cancelled')
            except Exception:LOG.exception('Unable to cancel undelivered Mini Bet invite')
            raise

    async def start_private(self,update,context):
        chat,user=update.effective_chat,update.effective_user
        args=list(context.args or [])
        if not chat or chat.type!='private' or not user or not args or not args[0].startswith('bet_'):
            return  # Chess and other /start handlers remain untouched.
        mid=args[0][4:]
        if not re.fullmatch('[0-9a-f]{24}',mid):
            await self.s.bot.send_message(chat.id,'Convite Inválido.')
            raise ApplicationHandlerStop
        try:
            state=await asyncio.to_thread(self.engine.state,mid,user.id)
            if state['status'] not in ('invited','ready') or state['expires']<=time.time():
                raise ArenaError('Convite Encerrado.')
            chess=getattr(self.s,'chess_web_v62767',None)
            if chess is None:raise ArenaError('Mini Chess Indisponível.')
            # ensure() validates the exact Chess instance; tunnel URL can rotate.
            url=await chess.web.ensure()
            if not isinstance(url,str) or not url.startswith('https://'):
                raise ArenaError('HTTPS Indisponível.')
            reply=await self.s.bot.send_message(
                chat.id,'BEHANC | Partida',reply_markup=self._webapp_buttons(url,mid))
            try:
                await asyncio.to_thread(self.dm_links.add,user.id,reply.message_id,mid,url,state['expires'])
            except Exception:LOG.exception('Mini Bet DM URL tracking unavailable')
        except asyncio.CancelledError:raise
        except Exception as exc:
            LOG.warning('Mini Bet private launch unavailable: %s',type(exc).__name__)
            await self.s.bot.send_message(chat.id,'Partida Indisponível. Abra Novamente Pelo Grupo.')
        raise ApplicationHandlerStop

    def _webapp_buttons(self,url,mid):
        botname=getattr(self.s.bot,'username','') or ''
        buttons=[[InlineKeyboardButton('Jogar',web_app=WebAppInfo(url=f'{url}/arena/?match={mid}'))]]
        if re.fullmatch(r'[A-Za-z0-9_]{5,32}',botname):
            buttons.append([InlineKeyboardButton('Atualizar Acesso',url=f'https://t.me/{botname}?start=bet_{mid}')])
        return InlineKeyboardMarkup(buttons)

    async def _sync_https_once(self):
        chess=getattr(self.s,'chess_web_v62767',None)
        if chess is None:return
        url=await chess.web.ensure()
        pending=await asyncio.to_thread(self.dm_links.pending,url,20)
        for link in pending:
            try:
                await self.s.bot.edit_message_reply_markup(
                    chat_id=link['user_id'],message_id=link['message_id'],
                    reply_markup=self._webapp_buttons(url,link['match_id']))
                await asyncio.to_thread(self.dm_links.mark,link['user_id'],link['message_id'],url)
            except BadRequest as exc:
                if 'not modified' in str(exc).lower():
                    await asyncio.to_thread(self.dm_links.mark,link['user_id'],link['message_id'],url)
                elif any(x in str(exc).lower() for x in ('not found','cannot be edited','message to edit')):
                    await asyncio.to_thread(self.dm_links.forget,link['user_id'],link['message_id'])
            except TelegramError as exc:
                LOG.warning('Mini Bet DM link refresh deferred: %s',type(exc).__name__)

    async def https_sync_loop(self):
        # No BotFather URL updates needed. Chess discovers and probes the live tunnel.
        await asyncio.sleep(5)
        delay=20
        while True:
            try:
                await self._sync_https_once()
                delay=20
            except asyncio.CancelledError:raise
            except Exception as exc:
                # No tunnel on this device: back off to 10 min instead of hammering every 20 s.
                if delay==20:LOG.warning('Mini Bet Chess HTTPS unavailable, backing off: %s',type(exc).__name__)
                delay=min(600,delay*3)
            await asyncio.sleep(delay)

    async def remember(self,update,context):
        user,chat=update.effective_user,update.effective_chat
        if not user or not chat or not user.username:return
        k=(chat.id,user.id)
        if self._seen.get(k,0)>time.monotonic():return
        self._seen[k]=time.monotonic()+300
        if len(self._seen)>10000:self._seen={k:v for k,v in self._seen.items() if v>time.monotonic()}
        await asyncio.to_thread(self.engine.remember,chat.id,user.id,user.username,user.full_name)

    async def stats(self,update,context):
        chat,user,msg=await self._check_group(update)
        other=getattr(getattr(msg,'reply_to_message',None),'from_user',None)
        target=other or user
        account=await asyncio.to_thread(self.engine.stats,chat.id,target.id)
        account=account or {'balance':1000,'wins':0,'losses':0,'played':0}
        body=(f'<b>{_name(target.full_name)}</b>\n'
              f'Pontos: {account["balance"]}\nVitórias: {account["wins"]}\n'
              f'Derrotas: {account["losses"]}\nPartidas: {account["played"]}')
        await self.s.bot.send_message(chat.id,body,parse_mode='HTML',message_thread_id=getattr(msg,'message_thread_id',None))

    async def performance(self,update,context):
        chat,user,msg=update.effective_chat,update.effective_user,update.effective_message
        if not chat or chat.type not in ('group','supergroup') or not user or not msg:
            raise ArenaError('Use /perf Em Um Grupo.')
        monitor=getattr(self.s,'runtime_health',None)
        report=monitor.snapshot() if monitor else {}
        worker=getattr(self.s,'workload',None)
        status=worker.status() if worker else {}
        supervisor=getattr(self.s,'task_supervisor',None)
        states=supervisor.states if supervisor else {}
        body=('<b>MEDIA GUARD | PERFORMANCE</b>\n'
              f'Event Loop p95: {report.get("lag_p95_ms","n/a")} ms\n'
              f'Max Loop Lag: {report.get("lag_max_ms","n/a")} ms\n'
              f'Peak RAM: {report.get("rss_peak_mb","n/a")} MiB\n'
              f'Active Tasks: {report.get("tasks","n/a")}\n'
              f'Media Work: {"busy" if status.get("busy") else "idle"}\n'
              f'Waiting Media: {status.get("waiting",0)}\n'
              'Services: '+', '.join(f'{name}={value.get("status")}' for name,value in states.items()))
        await self.s.bot.send_message(chat.id,body,parse_mode='HTML',message_thread_id=getattr(msg,'message_thread_id',None))

    async def publish_commands(self):
        for scope in (BotCommandScopeDefault(),BotCommandScopeAllGroupChats(),BotCommandScopeAllChatAdministrators()):
            old=await self.s.bot.get_my_commands(scope=scope)
            kept=[x for x in old if not (x.command.startswith('bet') or x.command=='duel')]
            kept.extend([BotCommand('bet','Iniciar Partida'),BotCommand('betstats','Estatísticas Da Partida')])
            await self.s.bot.set_my_commands(kept,scope=scope)

    async def expiration_loop(self):
        while True:
            try:
                # BEHANC_SCREEN84_BET_BUSY: non-destructive cooldown for writer contention.
                # Do not turn SQLite busy into a hot retry loop or block PTB.
                try:
                    await asyncio.to_thread(self.engine.maintenance)
                except Exception as exc:
                    if type(exc).__name__ == 'OperationalError' and 'database is locked' in str(exc).lower():
                        await asyncio.sleep(30)
                        continue
                    raise
                for _ in range(5):
                    item=await asyncio.to_thread(self.engine.claim_outbox)
                    if not item:break
                    await run_delivery(self.s.bot,self.engine,item)
            except asyncio.CancelledError:raise
            except Exception:LOG.exception('Mini Bet outbox cycle failed')
            await asyncio.sleep(2)
