"""Consistent, permission-scoped Telegram command menus.

One publisher owns all menu scopes. Never infer permission from menu visibility:
execution-time authorization remains in pre-existing protected handlers.
"""
from __future__ import annotations
import asyncio
from dataclasses import dataclass
import html
import logging
from telegram.error import BadRequest
import time
from telegram import (BotCommand, BotCommandScopeAllGroupChats,
    BotCommandScopeAllChatAdministrators, BotCommandScopeAllPrivateChats,
    BotCommandScopeChat, BotCommandScopeChatAdministrators,
    BotCommandScopeDefault)
from .utils import registered_commands

LOG=logging.getLogger('media_guard.final75.menus')
MAX_MENU=90
# Audited public additions; unknown extension commands default to hidden in member menus.
MEMBER=(
    'help','start','id','quiz','quizeasy','quizmed','quizhard','quiztopics',
    'chess','msg','cw','qw','who','actv','im','w','d','gc','v','ship','cf','coin','ttt',
    'music','download','s','dork','trs','f','brain','news','facts',
    'party','bet','duel','betbalance','bethistory','betrank','betverify','betgames',
    'truth','dare','wyr','nhie','icebreaker','betcancel','gift','profile','ranking','rank',
)
VOICE=(
    'play','screen','callhealth','queue','nowplaying',
    'pause','resume','skip','stop','volume','playtime','call',
)
ADMIN=(
    'panel','groups','delc','types','antidelete','reports','errors','report','perf',
    'games','news','videonews','headlines','cyber','science','history','brain','f',
    'shitpost','memes','facts','debate','automation','betcover','download',
    'screencover','wcover','visualcover','xpcover','shipcover','dcover','tcover',
    'giftorders',
)
OWNER=('p','beconfig','dcover','flogo','screencover','visualcover','shipcover','wcover','xpcover')
OWNER_ONLY=frozenset({'p','beconfig','dcover','flogo','screencover','visualcover','shipcover','wcover','xpcover','tcover','giftorders'})
SENSITIVE=frozenset(ADMIN) | frozenset(OWNER) | {'mtproto','mtprotoadd','mtprotoassign','admin','ban','unban','kick'}
EXCLUDE=frozenset({'bot','memes','profile','rank','ranking'})  # deprecated/hidden aliases
DESCRIPTIONS={
'help':('Ver comandos disponíveis','View available commands'),
'start':('Abrir o bot','Open bot'),
'id':('Mostrar identificadores','Show IDs'),
'chess':('Jogar xadrez no Mini App','Play chess in the Mini App'),
'msg':('Mensagens observadas hoje','Messages observed today'),
'cw':('Ranking de chamadas','Voice-call ranking'),
'qw':('Ranking de quizzes','Quiz ranking'),
'betcancel':('Cancelar desafio pendente','Cancel pending challenge'),
'gift':('Explorar presentes disponíveis','Explore available gifts'),
'quiz':('Responder a um quiz','Answer a quiz'),
'quizeasy':('Quiz fácil','Easy quiz'),
'quizmed':('Quiz intermediário','Medium quiz'),
'quizhard':('Quiz difícil','Hard quiz'),
'quiztopics':('Explorar matérias','Explore quiz subjects'),
'im':('Ver experiência e nível','View XP and level'),
'w':('Ranking de mensagens','Message ranking'),
'd':('Ranking do grupo','Group leaderboard'),
'who':('Perfil do usuário','User profile'),
'actv':('Atividade do grupo','Group activity'),
'gc':('Estatísticas do grupo','Group statistics'),
'v':('Foto do perfil','Profile photograph'),
'ship':('Compatibilidade social','Social compatibility'),
'play':('Reproduzir música no grupo principal','Play music in the primary call'),
'screen':('Transmitir vídeo no grupo principal','Broadcast video in the primary call'),
'queue':('Fila de músicas','Music queue'),
'music':('Baixar música','Download music'),
'download':('Baixar mídia','Download media'),
'panel':('Configurações do grupo','Group settings'),
'delc':('Configurar exclusão automática','Configure automatic deletion'),
'errors':('Consultar erros do grupo','Group errors'),
'report':('Estatísticas de moderação','Moderation summary'),
'p':('Autorizar outro grupo','Authorize another group'),
'dcover':('Capa do ranking /d','Header image for /d'),
'flogo':('Logo dos cartões /f','Logo on /f cards'),
'beconfig':('Configurações privadas do proprietário','Owner-only configuration'),
'truth':('Verdade online','Online truth'),
'dare':('Desafio online','Online dare'),
'wyr':('Você prefere: duas opções','Would you rather'),
'nhie':('Eu nunca, versão online','Never have I ever'),
'icebreaker':('Iniciar conversa online','Start an online conversation'),
}

@dataclass(frozen=True)
class Plan:
    public: tuple[str,...]
    admin: tuple[str,...]
    owner: tuple[str,...]
    voice_public: tuple[str,...]
    voice_admin: tuple[str,...]

def build_plan(available):
    active = frozenset(available)
    visible=tuple(name for name in MEMBER if name in active and name not in EXCLUDE and name not in SENSITIVE)
    privileged=tuple(name for name in ADMIN if name in active and name not in OWNER_ONLY and name not in EXCLUDE)
    owner_extra=tuple(name for name in OWNER if name in active and name not in EXCLUDE)
    voice=tuple(name for name in VOICE if name in active)
    def dedup(seq):
        out=[]; seen=set()
        for name in seq:
            if name not in seen and name in active:
                out.append(name);seen.add(name)
        return tuple(out[:MAX_MENU])
    return Plan(public=dedup(visible),admin=dedup(visible+privileged),
                owner=dedup(visible+privileged+owner_extra+voice),
                voice_public=dedup(visible+voice),
                voice_admin=dedup(visible+privileged+voice))

def description(name,lang='en'):
    base=DESCRIPTIONS.get(name)
    if base:
        return base[0 if lang=='pt' else 1][:256]
    return ('Abrir /'+name if lang=='pt' else 'Open /'+name)[:256]

def commands(names,lang='en'):
    return [BotCommand(name,description(name,lang)) for name in names]

class MenuPublisher:
    def __init__(self,application,service):
        self.app=application;self.s=service
        self.plan=None
        self.last_scope={}
        self._lock=asyncio.Lock()
        self._member_role_cache={}

    @property
    def owner_id(self):
        from ..handlers import OWNER_ID
        return OWNER_ID

    @property
    def primary_chat(self):
        return int(getattr(getattr(self.s.voice,'cfg',None),'chat_id',0) or 0)

    def _plan(self):
        self.plan=build_plan(registered_commands(self.app))
        return self.plan

    async def _send(self,scope,names,lang='en'):
        if not names:return
        await self.s.bot.set_my_commands(commands(names,lang),scope=scope)

    def _groups(self):
        multigroup=getattr(self.s,'multigroup',None)
        if not multigroup:return {}
        result={int(cid):lang for cid,(lang,*_) in getattr(multigroup.registry,'records',{}).items()}
        for cid in getattr(multigroup,'baseline',()):
            result.setdefault(int(cid),'pt')
        return result

    async def publish_commands(self):
        """Called instead of legacy overlapping command publishers, once per startup."""
        async with self._lock:
            p=self._plan()
            # Default and generic group scopes never disclose owner/admin commands.
            steps=[
                (BotCommandScopeDefault(),p.public,'en'),
                (BotCommandScopeAllPrivateChats(),tuple(n for n in p.public if n in ('start','help','id','music','v','truth','dare','wyr','nhie','icebreaker')),'en'),
                (BotCommandScopeAllGroupChats(),p.public,'en'),
                (BotCommandScopeAllChatAdministrators(),p.admin,'en'),
                (BotCommandScopeChat(self.owner_id),p.public,'en'),  # MG79: never advertise owner tools
            ]
            primary=self.primary_chat
            for cid,lang in self._groups().items():
                lang='en'  # MG77: public interface standardized in English
                all_member=p.voice_public if cid==primary else p.public
                all_admin=p.voice_admin if cid==primary else p.admin
                steps.extend(((BotCommandScopeChat(cid),all_member,lang),
                              (BotCommandScopeChatAdministrators(cid),all_admin,lang)))
            good=0
            # MG107: avoid duplicate requests to scopes already rejected as unreachable.
            # A failed group/member scope does not suppress global command menus.
            unavailable_scopes=set()
            for scope,names,lang in steps:
                scope_chat=getattr(scope,'chat_id',None)
                if scope_chat is not None and str(scope_chat) in unavailable_scopes:
                    continue
                try:
                    await self._send(scope,names,lang)
                    good+=1
                except Exception as exc:
                    detail=str(exc).casefold()
                    missing=isinstance(exc,BadRequest) and any(
                        part in detail for part in ('chat not found','user not found',
                                                    'bot was blocked','not enough rights',
                                                    'chat_id is empty','chat not accessible'))
                    if missing and scope_chat is not None:
                        unavailable_scopes.add(str(scope_chat))
                        LOG.info('MG107 MENU | inaccessible_scope_skipped | type=%s',type(scope).__name__)
                    else:
                        LOG.warning('Menu scope %s unavailable: %s',type(scope).__name__,type(exc).__name__)
            LOG.info('command menus | scopes=%s/%s | public=%s | admin=%s',good,len(steps),len(p.public),len(p.admin))
            return good

    async def publish_chat(self,chat_id,language='en'):
        async with self._lock:
            p=self._plan();cid=int(chat_id)
            voice=cid==self.primary_chat
            names=p.voice_public if voice else p.public
            admin_names=p.voice_admin if voice else p.admin
            await self._send(BotCommandScopeChat(cid),names,'en')
            await self._send(BotCommandScopeChatAdministrators(cid),admin_names,'en')

    async def refresh_private(self,user_id,is_admin):
        from telegram import BotCommandScopeChat
        p=self._plan()
        name=p.public  # MG79: owner/admin tools remain executable but unlisted in private picker
        await self._send(BotCommandScopeChat(int(user_id)),name,'en')

    async def check_admin(self,update):
        user=getattr(update,'effective_user',None)
        chat=getattr(update,'effective_chat',None)
        if not user or not chat:return False
        if int(user.id)==self.owner_id:return True
        if chat.type=='private':
            try:return bool(await self.s.user_groups(user.id))
            except Exception:return False
        if chat.type not in ('group','supergroup'):return False
        # Brief per-user cache; never used for changing settings, only display.
        key=(int(chat.id),int(user.id));now=time.monotonic()
        old=self._member_role_cache.get(key)
        if old and old[1]>now:return old[0]
        try:
            result=await asyncio.wait_for(self.s.bot.get_chat_member(chat.id,user.id),timeout=3)
            role=result.status in ('creator','administrator','owner')
        except Exception:
            role=False
        if len(self._member_role_cache)>256:self._member_role_cache.clear()
        self._member_role_cache[key]=(role,now+15)
        return role

    def page_items(self,scope,*,primary):
        p=self._plan()
        # MG79: /help is public for EVERY role. No private settings or role labels.
        return p.voice_public if primary else p.public

    async def help(self,update,context):
        chat=update.effective_chat;user=update.effective_user
        if not chat or not user:return
        role='member'  # MG79: identical public help for owner, admins and members
        page=0
        try:
            if context.args and context.args[0].isdigit():page=int(context.args[0])-1
        except Exception:pass
        text,mark=self._page(role,chat.id,page)
        await self.s.bot.send_message(chat_id=chat.id,text=text,parse_mode='HTML',reply_markup=mark,
                                      message_thread_id=getattr(update.effective_message,'message_thread_id',None))

    def _page(self,role,chat_id,page):
        from telegram import InlineKeyboardMarkup,InlineKeyboardButton
        items=self.page_items(role,primary=int(chat_id)==self.primary_chat)
        if not items:
            return 'No commands available.',None
        page_size=18
        pages=max(1,(len(items)+page_size-1)//page_size)
        page=max(0,min(int(page),pages-1))
        raw=items[page*page_size:(page+1)*page_size]
        # No "commands owner" banner or private-role disclosure.
        lines=[f'<b>/{html.escape(n)}</b>  <i>{html.escape(description(n, "en"))}</i>' for n in raw]
        buttons=[]
        if page>0:buttons.append(InlineKeyboardButton('Previous',callback_data=f'bc75:h:{page-1}',style='primary'))
        if page+1<pages:buttons.append(InlineKeyboardButton('Next',callback_data=f'bc75:h:{page+1}',style='primary'))
        return '\n'.join(lines),InlineKeyboardMarkup([buttons]) if buttons else None

    async def help_callback(self,update,context):
        q=update.callback_query
        if not q:return
        await q.answer()
        chat=update.effective_chat;user=update.effective_user
        if not chat or not user:return
        role='member'  # MG79: pagination never reveals owner/admin tools
        page=int(q.data.rsplit(':',1)[-1]) if (q.data or '').split(':')[-1].isdigit() else 0
        text,mark=self._page(role,chat.id,page)
        try:
            if getattr(q.message,'text',None) is None:
                await self.s.bot.send_message(chat_id=chat.id,text=text,parse_mode='HTML',reply_markup=mark)
            else:
                await q.edit_message_text(text,parse_mode='HTML',reply_markup=mark)
        except Exception as exc:
            if 'not modified' not in str(exc).lower():
                LOG.warning('Help edit failed: %s',type(exc).__name__)

    async def owner_config(self,update,context):
        user=update.effective_user;chat=update.effective_chat
        if not user or not chat or chat.type!='private' or user.id!=self.owner_id:
            return  # Do not reveal even which private settings exist.
        primary=self.primary_chat
        group_count=len(self._groups())
        body=(f'<b>Private settings</b>\n'
              f'Authorized groups: <code>{group_count}</code>\n'
              f'Primary MTProto group configured: <code>{str(bool(primary < 0)).lower()}</code>\n'
              'Use /p to authorize groups. Voice remains bound to the primary group.\n'
              'Administrative actions are validated when executed.')
        await self.s.bot.send_message(chat_id=chat.id,text=body,parse_mode='HTML')
