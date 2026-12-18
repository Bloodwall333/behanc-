"""Consistent, permission-scoped Telegram command menus.

One publisher owns all menu scopes. Never infer permission from menu visibility:
execution-time authorization remains in pre-existing protected handlers.
"""
from __future__ import annotations
import asyncio
import hashlib
import json
from pathlib import Path
from dataclasses import dataclass
import logging
from telegram.error import BadRequest
import time
from telegram import (BotCommand, BotCommandScopeAllGroupChats,
    BotCommandScopeAllChatAdministrators, BotCommandScopeAllPrivateChats,
    BotCommandScopeChat, BotCommandScopeChatAdministrators,
    BotCommandScopeDefault)
from .utils import registered_commands

LOG=logging.getLogger('media_guard.final75.menus')
MAX_MENU=100  # Telegram's limit
# Audited public additions; unknown extension commands default to hidden in member menus.
MEMBER=(
    'help','start','id','quiz','quizeasy','quizmed','quizhard','quiztopics',
    'chess','msg','cw','qw','who','actv','im','w','d','gc','v','ship','cf','coin','ttt',
    'music','download','s','trs','f','brain','news','facts',
    'party','bet','duel','betbalance','bethistory','betrank','betverify','betgames',
    'truth','dare','wyr','nhie','icebreaker','betcancel','gift','profile','ranking','rank',
)
# Public commands that other modules' menu edits must not drop.
MEMBER_EXTRA=('afk','meow','q','str','tts')
VOICE=(
    'play','screen','callhealth','queue','nowplaying',
    'pause','resume','skip','stop','volume','playtime','call',
)
ADMIN=(
    'panel','groups','delc','types','antidelete','reports','errors','report','perf',
    'games','news','videonews','headlines','cyber','science','history','brain','f',
    'shitpost','memes','facts','debate','automation','betcover','download',
    'screencover','wcover','xpcover','shipcover','dcover','tcover',
    'giftorders','dw',
)
OWNER=('p','beconfig','dcover','flogo','screencover','shipcover','wcover','xpcover')
OWNER_ONLY=frozenset({'p','beconfig','dcover','flogo','screencover','shipcover','wcover','xpcover','tcover','giftorders'})
SENSITIVE=frozenset(ADMIN) | frozenset(OWNER) | {'mtproto','mtprotoadd','mtprotoassign','admin','ban','unban','kick'}
EXCLUDE=frozenset({'bot','memes','profile','rank','ranking'})  # deprecated/hidden aliases
# Hidden aliases that are in the menu but not in the command table.
ALIAS_DESCRIPTIONS={'cf':'Flip a coin'}
DESCRIPTIONS={}  # other modules may still register extra (text,text) pairs here

@dataclass(frozen=True)
class Plan:
    public: tuple[str,...]
    admin: tuple[str,...]
    owner: tuple[str,...]
    voice_public: tuple[str,...]
    voice_admin: tuple[str,...]

def _admin_only(name):
    from ..ui.commands import BY_NAME
    row=BY_NAME.get(name)
    return bool(row and row.admin)

def build_plan(available):
    active = frozenset(available)
    # Members never see a command the command table flags as admin.
    visible=tuple(name for name in (*MEMBER,*MEMBER_EXTRA) if name in active and name not in EXCLUDE and name not in SENSITIVE and not _admin_only(name))
    privileged=tuple(name for name in ADMIN if name in active and name not in OWNER_ONLY and name not in EXCLUDE)
    owner_extra=tuple(name for name in OWNER if name in active and name not in EXCLUDE)
    voice=tuple(name for name in VOICE if name in active)
    voice_members=tuple(name for name in voice if not _admin_only(name))
    def dedup(seq):
        out=[]; seen=set()
        for name in seq:
            if name not in seen and name in active:
                out.append(name);seen.add(name)
        return tuple(out[:MAX_MENU])
    return Plan(public=dedup(visible),admin=dedup(visible+privileged),
                owner=dedup(visible+voice+privileged+owner_extra),
                voice_public=dedup(visible+voice_members),
                voice_admin=dedup(visible+voice+privileged))

def description(name,lang='en'):
    """Menu text comes from the single command table (bot/ui/commands.py)."""
    from ..ui.commands import describe
    extra=DESCRIPTIONS.get(name)
    return (describe(name) or (extra[1] if extra else '') or ALIAS_DESCRIPTIONS.get(name) or 'Open /'+name)[:256]

def commands(names,lang='en'):
    return [BotCommand(name,description(name,lang)) for name in names]

class MenuPublisher:
    def __init__(self,application,service):
        self.app=application;self.s=service
        self.plan=None
        self.last_scope={}
        self._lock=asyncio.Lock()
        self._member_role_cache={}
        self._digests=None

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

    def _state_file(self):
        return Path(self.s.config.data_dir)/'menu_state.json'

    def _state(self):
        if self._digests is None:
            try:self._digests=json.loads(self._state_file().read_text())
            except (OSError,ValueError):self._digests={}
        return self._digests

    async def _send(self,scope,names,lang='en'):
        """Publish one scope, but only when its content differs from what was last published."""
        if not names:return False
        rows=commands(names,lang)
        key=json.dumps(scope.to_dict(),sort_keys=True)
        digest=hashlib.sha1(json.dumps([(r.command,r.description) for r in rows]).encode()).hexdigest()
        state=self._state()
        if state.get(key)==digest:return False
        await self.s.bot.set_my_commands(rows,scope=scope)
        state[key]=digest
        try:
            tmp=self._state_file().with_suffix('.tmp')
            tmp.write_text(json.dumps(state));tmp.replace(self._state_file())
        except OSError:
            LOG.warning('menu state not saved')
        return True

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
            good=0;sent=0
            # MG107: avoid duplicate requests to scopes already rejected as unreachable.
            # A failed group/member scope does not suppress global command menus.
            unavailable_scopes=set()
            for scope,names,lang in steps:
                scope_chat=getattr(scope,'chat_id',None)
                if scope_chat is not None and str(scope_chat) in unavailable_scopes:
                    continue
                try:
                    sent+=int(bool(await self._send(scope,names,lang)))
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
            LOG.info('command menus | scopes=%s/%s | sent=%s | public=%s | admin=%s',good,len(steps),sent,len(p.public),len(p.admin))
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
