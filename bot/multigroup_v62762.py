"""BEHANC 6.27.62: owner-authorized multigroup admission and opt-in localization.

Admission is DM-only and fail-closed. The legacy single-group MTProto voice engine is not modified.
Secondary groups use Bot API handlers only.
"""
# MG_MULTIGROUP_BOT_ONLY_v62762
from __future__ import annotations

import asyncio
import functools
import hashlib
import html
import inspect
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, BotCommandScopeChat
from telegram.ext import CallbackQueryHandler, CommandHandler

LOG = logging.getLogger('media_guard.multigroup_v62762')
LANGUAGES = OrderedDict([
    ('pt', 'Português'), ('en', 'English'), ('es', 'Español'),
    ('fr', 'Français'), ('de', 'Deutsch'), ('it', 'Italiano'),
    ('ar', 'العربية'), ('ru', 'Русский'),
])
MARKER = 'MG_MULTIGROUP_BOT_ONLY_v62762'
_ID = re.compile(r'^-\d{5,18}$')
_SAFE_SOURCE = re.compile(r'^\s*(?:[\d\W]+|https?://\S+|@\S+|/\w+(?:@\w+)?)\s*$', re.UNICODE)
_SENSITIVE = re.compile(r'(?:\b\d{6,}:\S{20,}|(?:api[_ -]?key|token|password|session[_ -]?string)\s*[:=])',re.I)
_PREFAB = {
  'en': {
    'Não foi possível publicar o quiz. Tente novamente.':'Could not publish the quiz. Please try again.',
    'CADERNO DE QUESTÕES':'QUESTION BOOKLET',
    'ENUNCIADO':'QUESTION',
    'Analise a questão e selecione a alternativa.':'Read the question and select an answer.',
    'DOCUMENTO DE PROVA':'EXAM DOCUMENT',
    'Questão revisada de raciocínio':'Reviewed reasoning question',
    'Quiz cognitivo revisado.':'Reviewed cognitive quiz.',
    'Fácil':'Easy','Médio':'Medium','Difícil':'Hard',
  },
}

class _MarkupSegments(HTMLParser):
    """Translate text nodes only, preserving actual Telegram HTML tags and attributes."""
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.tokens = []
        self.skip = 0
    def handle_starttag(self, tag, attrs):
        self.tokens.append(('raw', self.get_starttag_text()))
        if tag in ('code','pre'): self.skip+=1
    def handle_startendtag(self, tag, attrs):self.tokens.append(('raw', self.get_starttag_text()))
    def handle_endtag(self, tag):
        self.tokens.append(('raw',f'</{tag}>'))
        if tag in ('code','pre'):self.skip=max(0,self.skip-1)
    def handle_data(self, data):self.tokens.append(('raw' if self.skip else 'text',data))
    def handle_entityref(self,name):self.tokens.append(('raw','&'+name+';'))
    def handle_charref(self,name):self.tokens.append(('raw','&#'+name+';'))

class Registry:
    """A separate SQLite file avoids modifying any of MediaGuard's tables."""
    def __init__(self, data_dir):
        self.path = Path(data_dir)/'mg_multigroup_v62761.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():raise RuntimeError('Refusing symlinked group registry')
        self.lock = asyncio.Lock()
        self.records={}
        self._initialize()
    @contextmanager
    def _connect(self):
        conn=sqlite3.connect(str(self.path),timeout=10)
        try:
            conn.execute('PRAGMA busy_timeout=10000')
            conn.execute('PRAGMA journal_mode=WAL')
            with conn:yield conn
        finally:conn.close()
    def _initialize(self):
        with self._connect() as con:
            con.execute('''CREATE TABLE IF NOT EXISTS allowed(
              chat_id INTEGER PRIMARY KEY, language TEXT NOT NULL,
              title TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
              authorized_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)''')
            con.execute('''CREATE TABLE IF NOT EXISTS translations(
              cache_key TEXT PRIMARY KEY, value TEXT NOT NULL, at INTEGER NOT NULL)''')
            con.execute('''CREATE TABLE IF NOT EXISTS actions(
              id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER, action TEXT, chat_id INTEGER,
              owner_id INTEGER, detail TEXT)''')
            rows=con.execute('SELECT chat_id, language, title FROM allowed WHERE enabled=1').fetchall()
            self.records={int(chat_id):(lang,title) for chat_id,lang,title in rows if lang in LANGUAGES}
        os.chmod(self.path,0o600)
    async def authorize(self,chat_id,lang,title,owner_id):
        async with self.lock:
            await asyncio.to_thread(self._write,chat_id,lang,title,1,owner_id)
            self.records[int(chat_id)]=(lang,title)
    async def revoke(self,chat_id,owner_id):
        async with self.lock:
            await asyncio.to_thread(self._write,chat_id,None,'',0,owner_id)
            self.records.pop(int(chat_id),None)
    def _write(self,chat_id,lang,title,enabled,owner_id):
        now=int(time.time())
        with self._connect() as con:
            if enabled:
                con.execute('''INSERT INTO allowed(chat_id,language,title,enabled,authorized_at,updated_at)
                   VALUES(?,?,?,1,?,?) ON CONFLICT(chat_id) DO UPDATE SET
                   language=excluded.language,title=excluded.title,enabled=1,updated_at=excluded.updated_at''',
                   (int(chat_id),lang,title,now,now))
            else:con.execute('UPDATE allowed SET enabled=0,updated_at=? WHERE chat_id=?',(now,int(chat_id)))
            con.execute('INSERT INTO actions(at,action,chat_id,owner_id,detail) VALUES(?,?,?,?,?)',
                        (now,'authorize' if enabled else 'revoke',int(chat_id),int(owner_id),lang or ''))
    def cache_read(self,key):
        with self._connect() as con:
            row=con.execute('SELECT value FROM translations WHERE cache_key=? AND at>?',(key,int(time.time())-60*86400)).fetchone()
            return row[0] if row else None
    def cache_save(self,key,value):
        with self._connect() as con:
            con.execute('INSERT OR REPLACE INTO translations(cache_key,value,at) VALUES(?,?,?)',
                        (key,value,int(time.time())))

class Locale:
    """Bounded, cached opt-in translation of outgoing Telegram messages and polls.

    Does not translate user messages, identifiers, URLs, or outgoing payment payloads.
    If a provider is unavailable, original text is preserved with a log warning.
    """
    def __init__(self, service, registry, baseline):
        self.s,self.db,self.baseline=service,registry,frozenset(int(x) for x in baseline)
        self.sem=asyncio.Semaphore(2)
        self._recent={}
        self._backoff_until=0
        self._last_call=0
    def language(self,chat_id):
        try:cid=int(chat_id)
        except (ValueError,TypeError):return 'pt'
        row=self.db.records.get(cid)
        return row[0] if row else 'pt'
    async def translate_plain(self,text,lang):
        if lang=='pt' or not isinstance(text,str) or not text.strip():return text
        if text in _PREFAB.get(lang,{}):return _PREFAB[lang][text]
        if _SAFE_SOURCE.fullmatch(text) or _SENSITIVE.search(text):return text
        if len(text)>2800:return text
        key=hashlib.sha256((lang+'|'+text).encode('utf-8')).hexdigest()
        hit=self._recent.get(key)
        if hit is not None:return hit
        cached=await asyncio.to_thread(self.db.cache_read,key)
        if cached:
            if len(self._recent)>3000:self._recent.clear()
            self._recent[key]=cached
            return cached
        if time.monotonic()<self._backoff_until:return text
        try:
            async with self.sem:
                if time.monotonic()<self._backoff_until:return text
                # Existing Web client supplies timeouts/HTTPS policy. A configured
                # LibreTranslate endpoint is preferred, then bounded MyMemory.
                async def request():
                    cfg=self.s.config
                    from .translation import language as detect_language
                    src=detect_language(text)
                    if src==lang:return text
                    if src=='unknown':src='pt'
                    if cfg.libretranslate_url:
                        payload={'q':text,'source':src,'target':lang,'format':'text'}
                        if cfg.libretranslate_key:payload['api_key']=cfg.libretranslate_key
                        try:
                            r=await self.s.web.json(cfg.libretranslate_url.rstrip('/')+'/translate',method='POST',data=payload)
                            output=r.get('translatedText') if isinstance(r,dict) else None
                            if output:return output
                        except Exception:__import__('bot.behanc_v62862.reporting', fromlist=('swallowed',)).swallowed('bot/multigroup_v62762.py:178')
                    opts={'q':text,'langpair':src+'|'+lang}
                    if cfg.translation_email:opts['de']=cfg.translation_email
                    r=await self.s.web.json('https://api.mymemory.translated.net/get',params=opts)
                    if str(r.get('responseStatus'))!='200' or r.get('quotaFinished'):
                        raise RuntimeError('translation provider rejected request')
                    return r.get('responseData',{}).get('translatedText')
                result=await asyncio.wait_for(request(),timeout=5.0)
                if not isinstance(result,str) or not result.strip() or len(result)>4000:
                    raise RuntimeError('empty or oversized translation')
                # Keep numbers invariant in all translated questions and answers.
                result=html.unescape(result.strip())
                num=lambda t: sorted(re.findall(r'\b\d+(?:[.,]\d+)?\b',t))
                if num(result)!=num(text):
                    LOG.warning('Translation rejected: numbers changed | language=%s',lang)
                    return text
                await asyncio.to_thread(self.db.cache_save,key,result)
                if len(self._recent)>3000:self._recent.clear()
                self._recent[key]=result
                return result
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._backoff_until=time.monotonic()+60
            LOG.warning('Localization skipped | language=%s provider=%s',lang,type(exc).__name__)
            return text
    async def translate(self,text,lang,parse_mode=None):
        if lang=='pt' or not isinstance(text,str) or not text.strip():return text
        if parse_mode and str(parse_mode).upper().endswith('HTML'):
            parser=_MarkupSegments()
            try:parser.feed(text)
            except Exception:return text
            out=[]
            for typ,val in parser.tokens:
                translated=await self.translate_plain(val,lang) if typ=='text' and val.strip() else val
                out.append(html.escape(translated,quote=False) if typ=='text' and translated!=val else val)
            return ''.join(out)
        if parse_mode and str(parse_mode).upper().endswith('MARKDOWN_V2'):
            # Formatting escapes cannot be losslessly translated automatically.
            return text
        return await self.translate_plain(text,lang)
    async def render_quiz_image(self,chat_id,q,engine):
        lang=self.language(chat_id)
        if lang=='pt':return await asyncio.to_thread(engine.render_stimulus,q)
        visual=dict(q.visual or {})
        visual['_language']=lang
        for k in ('title','subtitle'):
            if isinstance(visual.get(k),str):visual[k]=await self.translate_plain(visual[k],lang)
        loc=replace(q,question=await self.translate_plain(q.question,lang),
                    category=await self.translate_plain(q.category,lang),visual=visual)
        return await asyncio.to_thread(engine.render_stimulus,loc)

    async def translate_markup(self,markup,lang):
        # Preserve callback_data, URLs and button types; change only visible labels.
        if not isinstance(markup,InlineKeyboardMarkup) or lang=='pt':return markup
        changed=False
        rows=[]
        for row in markup.inline_keyboard:
            cells=[]
            for button in row:
                try:
                    label=await self.translate_plain(button.text,lang)
                    if label!=button.text and len(label)<=64:
                        spec=button.to_dict()
                        spec['text']=label
                        button=InlineKeyboardButton(**spec)
                        changed=True
                except Exception:
                    __import__('bot.behanc_v62862.reporting', fromlist=('swallowed',)).swallowed('bot/multigroup_v62762.py:244')
                cells.append(button)
            rows.append(cells)
        return InlineKeyboardMarkup(rows) if changed else markup

    def intercept(self):
        # ExtBot is a concrete Telegram object with slots: patch the class's
        # async method, not an instance attribute. Only this exact bot is affected.
        cls=type(self.s.bot)
        methods={'send_message':('text',), 'edit_message_text':('text',),
                 'send_photo':('caption',), 'edit_message_caption':('caption',),
                 'send_video':('caption',),'send_document':('caption',),
                 'send_audio':('caption',),
                 'send_animation':('caption',), 'send_voice':('caption',),
                 'send_poll':('question','options','explanation','description')}
        installed=[]
        for name,fields in methods.items():
            original=getattr(cls,name,None)
            if not inspect.iscoroutinefunction(original):continue
            if getattr(original,'__mg_multigroup_v62761__',False):continue
            signature=inspect.signature(original)
            # No guessing based on argument positions for unsupported signatures.
            if 'chat_id' not in signature.parameters:continue
            @functools.wraps(original)
            async def wrapped(bot,*args,_method=original,_sig=signature,_fields=fields,_name=name,**kwargs):
                if bot is not self.s.bot:
                    return await _method(bot,*args,**kwargs)
                try:
                    call=_sig.bind_partial(bot,*args,**kwargs)
                except TypeError:
                    return await _method(bot,*args,**kwargs)
                lang=self.language(call.arguments.get('chat_id'))
                if lang=='pt':return await _method(bot,*args,**kwargs)
                for field in _fields:
                    value=call.arguments.get(field)
                    if isinstance(value,str) and field not in ('options',):
                        translated=await self.translate(value,lang,call.arguments.get('parse_mode') if field in ('text','caption') else None)
                        limit=({'text':4096,'caption':1024,'question':300,
                                'explanation':200,'description':512}.get(field,100))
                        if len(translated)<=limit:call.arguments[field]=translated
                    elif field=='options' and isinstance(value,(tuple,list)):
                        localized=await asyncio.gather(*(self.translate_plain(opt,lang) if isinstance(opt,str) else asyncio.sleep(0, result=opt) for opt in value))
                        if all(not isinstance(x,str) or len(x)<=100 for x in localized) and len(set(str(x) for x in localized))==len(localized):
                            call.arguments[field]=localized
                if call.arguments.get('reply_markup') is not None:
                    call.arguments['reply_markup']=await self.translate_markup(call.arguments['reply_markup'],lang)
                return await _method(*call.args,**call.kwargs)
            wrapped.__mg_multigroup_v62761__=True
            setattr(cls,name,wrapped)
            installed.append(name)
        LOG.info('Bot localization installed | methods=%s',','.join(installed))
        return installed

class MultiGroup:
    def __init__(self,app,service,owner_id,baseline):
        self.app,self.s,self.owner_id=app,service,int(owner_id)
        self.baseline=frozenset(int(x) for x in baseline)
        self.registry=Registry(service.config.data_dir)
        self.locale=Locale(service,self.registry,self.baseline)
        self.pending={}
        self.blocked_voice=frozenset({'play','screen','pause','resume','next','skip','volume','stop','leave','call','voice','mtproto','mtprotoadd','mtprotoassign'})
    def is_allowed(self,chat_id):
        try:cid=int(chat_id)
        except (ValueError,TypeError):return False
        return cid in self.baseline or cid in self.registry.records
    def language(self,chat_id):return self.locale.language(chat_id)
    async def render_quiz_image(self,chat_id,q,engine):
        return await self.locale.render_quiz_image(chat_id,q,engine)
    async def route_guard(self, update, context):
        """Fail-closed for unauthorized chats; no secondary voice access.

        Register ahead of normal handlers but don't stop updates without a group
        message/callback. Primary group and DM are never changed.
        """
        from telegram.ext import ApplicationHandlerStop
        chat=update.effective_chat
        if not chat or chat.type not in ('group','supergroup'):
            return
        cid=int(chat.id)
        if cid in self.baseline:
            return
        if cid not in self.registry.records:
            raise ApplicationHandlerStop
        msg=update.effective_message
        text=(getattr(msg,'text',None) or '') if msg is not None else ''
        if text.startswith('/'):
            first=text.split(None,1)[0][1:].split('@',1)[0].casefold()
            if first in self.blocked_voice:
                # No voice controller invocation and no MTProto helper on secondary groups.
                raise ApplicationHandlerStop
        cq=getattr(update,'callback_query',None)
        if cq and isinstance(cq.data,str):
            # Prevent stale keyboard actions belonging to voice transports.
            prefix=cq.data.split(':',1)[0].casefold()
            if prefix in ('screen','voice','music','play','mtproto','call'):
                try:await cq.answer('Unavailable in this group.',show_alert=True)
                except Exception:__import__('bot.behanc_v62862.reporting', fromlist=('swallowed',)).swallowed('bot/multigroup_v62762.py:341')
                raise ApplicationHandlerStop

    def is_owner_dm(self,update):
        chat=update.effective_chat
        user=update.effective_user
        return (chat is not None and chat.type=='private' and user is not None
                and user.id==self.owner_id and chat.id==user.id)
    async def _group(self,chat_id):
        group=await self.s.bot.get_chat(chat_id)
        if group.type not in ('group','supergroup'):
            raise ValueError('O ID não corresponde a um grupo ou supergrupo.')
        me=await self.s.bot.get_chat_member(chat_id,self.s.bot.id)
        if me.status not in ('administrator','creator'):
            raise PermissionError('Adicione BEHANC como administrador do grupo.')
        return group
    async def command(self,update,context):
        if not self.is_owner_dm(update):return
        args=list(context.args)
        if not args or args[0].lower() in ('list','lista'):
            rows=[f'{cid} · {LANGUAGES[lang]} · {title[:38]}' for cid,(lang,title) in sorted(self.registry.records.items())]
            msg='BEHANC | GRUPOS AUTORIZADOS\n'+'\n'.join(rows[:50]) if rows else 'Nenhum grupo adicional autorizado.'
            await update.effective_message.reply_text(msg+'\n\n/p -100... para adicionar\n/p revoke -100... para revogar',do_quote=False)
            return
        if args[0].lower() in ('revoke','revogar','remove'):
            if len(args)!=2 or not _ID.fullmatch(args[1]):
                await update.effective_message.reply_text('Uso: /p revoke -1001234567890',do_quote=False);return
            cid=int(args[1])
            if cid in self.baseline:
                await update.effective_message.reply_text('Este grupo está na lista original fixa. Não será revogado por /p.',do_quote=False);return
            await self.registry.revoke(cid,self.owner_id)
            # Stop future schedules and moderations without dropping history.
            await self.s.db.execute('''UPDATE groups SET active=0,enabled=0,news_enabled=0,games_enabled=0 WHERE chat_id=?''',(cid,))
            await self.s.db.execute('UPDATE content_settings SET enabled=0 WHERE chat_id=?',(cid,))
            await update.effective_message.reply_text('Autorização revogada. Dados preservados.',do_quote=False)
            return
        if len(args)!=1 or not _ID.fullmatch(args[0]):
            await update.effective_message.reply_text('Uso: /p -1001234567890',do_quote=False);return
        cid=int(args[0])
        try:group=await self._group(cid)
        except Exception as exc:
            LOG.info('Owner group verification failed: %s',type(exc).__name__)
            await update.effective_message.reply_text('Não foi possível verificar o grupo. Confirme o ID e conceda privilégios de administrador ao bot.',do_quote=False)
            return
        nonce=secrets.token_hex(5)
        self.pending[nonce]=(cid,group.title or str(cid),time.monotonic()+300)
        self.pending={k:v for k,v in list(self.pending.items())[-30:] if v[2]>time.monotonic()}
        btn=[[InlineKeyboardButton(label,callback_data=f'mgp:{nonce}:{code}')
              for code,label in list(LANGUAGES.items())[i:i+2]] for i in range(0,len(LANGUAGES),2)]
        await update.effective_message.reply_text(
            f'BEHANC | AUTORIZAR GRUPO\n{group.title or cid}\nID: {cid}\n\nQual é o idioma oficial deste grupo?',
            reply_markup=InlineKeyboardMarkup(btn),do_quote=False)
    async def callback(self,update,context):
        q=update.callback_query
        if not q or not q.data or not q.data.startswith('mgp:'):return
        if not self.is_owner_dm(update):
            await q.answer('Acesso restrito.',show_alert=True);return
        try:_,nonce,lang=q.data.split(':',2)
        except ValueError:
            await q.answer('Seleção inválida.',show_alert=True);return
        state=self.pending.get(nonce)
        if not state or state[2]<time.monotonic() or lang not in LANGUAGES:
            await q.answer('Esta seleção expirou. Use /p novamente.',show_alert=True);return
        cid,title,_=state
        self.pending.pop(nonce,None)
        try:
            group=await self._group(cid)
            await self.s.db.ensure_group(cid,group.title or title,self.owner_id)
            await self.registry.authorize(cid,lang,group.title or title,self.owner_id)
        except Exception as exc:
            LOG.exception('Group authorization failed | chat=%s',cid)
            await q.answer('Falha na autorização. Verifique os logs.',show_alert=True)
            return
        await q.answer('Grupo autorizado.')
        await q.edit_message_text(f'BEHANC | AUTORIZADO\nGrupo: {group.title or title}\nID: {cid}\nIdioma: {LANGUAGES[lang]}\n\nEste grupo utiliza apenas comandos do Bot API.')
        # MG_FINAL_CORE_62775: role-aware menu on group authorization
        try:
            publisher = getattr(self.s, "final_core", None)
            if publisher is not None:
                await publisher.menus.publish_chat(cid, lang)
        except Exception as exc:
            LOG.warning("Per-group scoped menu unavailable: %s", type(exc).__name__)

def install(app,service):
    from .content_delivery_v622 import allowed_group_ids
    from .handlers import OWNER_ID
    chat_id=getattr(getattr(service.voice,'cfg',None),'chat_id',0)
    baseline=allowed_group_ids(chat_id)
    plugin=MultiGroup(app,service,OWNER_ID,baseline)
    service.multigroup=plugin
    from telegram.ext import MessageHandler, filters
    app.add_handler(MessageHandler(filters.ALL,plugin.route_guard),group=-100)
    app.add_handler(CallbackQueryHandler(plugin.route_guard),group=-100)
    app.add_handler(CommandHandler('p',plugin.command),group=-1)
    app.add_handler(CallbackQueryHandler(plugin.callback,pattern=r'^mgp:'),group=-1)
    # Secondary chats are Bot API only. No auxiliary MTProto registration.
    # No runtime translation: text is English at the source.
    LOG.info('BEHANC multigroup admission initialized | persisted=%s original=%s',
             len(plugin.registry.records),len(baseline))
    return plugin
