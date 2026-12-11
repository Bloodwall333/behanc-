"""MediaGuard 6.22: bounded Telegraph editorial delivery, group authorization and prefetch.

Opt-in add-on; no database migrations. A source's unavailable full article is
never fabricated, and an unavailable Telegraph page prevents a broken post.
"""
from __future__ import annotations
from .publication_guard_v62854 import visual_kwargs as _be54_visual_kwargs  # BEHANC_CONTENT_RECOVERY_62854
from .be47_binding import dispatch as be47_dispatch  # BE47_OPS_RUNTIME
from .runtime_xp_v628424 import delegate_compatible as delegate_compatible424  # BE424_RUNTIME_XP

import asyncio
import hashlib
import html
import json
import logging
import os
import random
import re
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, ChatMemberHandler,
                          CommandHandler, MessageHandler, filters)
from telegram.error import BadRequest, Forbidden, TelegramError

from .web import SourceUnavailable, public_url

LOG = logging.getLogger('media_guard.editorial')
TOPICS = ('news','facts','debate','headlines','cyber','science','history','videonews')
IMMEDIATE = ('sfacts','sdebate','sheadlines','scyber','sscience','shistory',
             'svideonews','snews','sbrain','squiz','sphilosophy','smemes')
INSTANT_KIND = dict(zip(IMMEDIATE,('facts','debate','headlines','cyber','science',
                                  'history','videonews','news','brain','quiz','philosophy','memes')))
BRAZIL_SIGNALS = ('brasil','brazil','brasileir','brasília','brasilia','rio de janeiro',
                  'são paulo','sao paulo','g1','globo','uol','folha','estadão','estadao',
                  'agência brasil','agencia brasil','bandnews','record news','cnn brasil')


def button(text, *, url=None, callback_data=None, green=True):
    options = {'url':url} if url is not None else {'callback_data':callback_data}
    try:
        return InlineKeyboardButton(text, style='success' if green else 'primary', **options)
    except TypeError:
        return InlineKeyboardButton(text, **options)


def allowed_group_ids(voice_chat_id=0, environ=None):
    env = os.environ if environ is None else environ
    explicit = env.get('MEDIAGUARD_ALLOWED_GROUP_IDS','').strip()
    raw = explicit if explicit else str(voice_chat_id or env.get('VOICE_CHAT_ID','')).strip()
    items = [x.strip() for x in re.split(r'[;,\s]+',raw) if x.strip()]
    if not items:
        raise RuntimeError('Configure VOICE_CHAT_ID or MEDIAGUARD_ALLOWED_GROUP_IDS to enable group guard')
    if len(items)>100 or any(not re.fullmatch(r'-\d{5,18}', x) for x in items):
        raise RuntimeError('Group allowlist contains invalid negative Telegram chat IDs')
    return frozenset(map(int, items))


def _safe_label(value):
    return re.sub(r'[\x00-\x1f\x7f]+',' ',str(value or '')).strip()[:150]


def _shorten(value,limit=2100):
    value=re.sub(r'\s+',' ',str(value or '')).strip()
    return value[:limit]


class GroupGuard:
    def __init__(self,service,owner_id):
        self.s=service
        self.owner_id=int(owner_id)
        self.allowed=allowed_group_ids(getattr(getattr(service,'voice',None),'cfg',None).chat_id
                                       if getattr(getattr(service,'voice',None),'cfg',None) else 0)
        self.last_notice={}

    def accepts(self,chat):
        # MG_MULTIGROUP_I18N_v62761 | persistent owner-approved groups alongside static allowlist
        extra=getattr(self.s,'multigroup',None)
        return (not chat or chat.type not in ('group','supergroup')
                or chat.id in self.allowed or bool(extra and extra.is_allowed(chat.id)))

    async def _notify(self, chat_id, actor):
        if not actor or getattr(actor,'is_bot',False):return
        ident=(chat_id,actor.id)
        now=time.monotonic()
        if self.last_notice.get(ident,0)>now:return
        self.last_notice[ident]=now+1800
        if len(self.last_notice)>5000:
            self.last_notice={k:v for k,v in self.last_notice.items() if v>now}
        profile=('https://t.me/'+actor.username if getattr(actor,'username',None)
                 and re.fullmatch(r'[A-Za-z0-9_]{5,32}',actor.username)
                 else f'tg://user?id={actor.id}')
        text=f'{html.escape(_safe_label(getattr(actor,"full_name","User")))} You tried to add this section to a group ID that is not allowed.\n<code>{chat_id}</code>'
        try:
            await self.s.bot.send_message(self.owner_id,text,parse_mode='HTML',
                   reply_markup=InlineKeyboardMarkup([[button('contact',url=profile)]]))
        except (TelegramError,ValueError) as exc:
            LOG.warning('Owner DM unavailable: %s',type(exc).__name__)

    async def messages(self,update,context):
        chat=update.effective_chat
        if not self.accepts(chat):
            actor=update.effective_user
            # Notification only on commands, never for every ordinary message.
            msg=getattr(update,'effective_message',None)
            if msg and (msg.text or '').startswith('/'):
                await self._notify(chat.id,actor)
            raise ApplicationHandlerStop

    async def callbacks(self,update,context):
        chat=update.effective_chat
        if not self.accepts(chat):
            if update.callback_query:
                try:await update.callback_query.answer('This group is not authorized.',show_alert=True)
                except TelegramError:pass
            await self._notify(chat.id,update.effective_user)
            raise ApplicationHandlerStop

    async def membership(self,update,context):
        chat=update.effective_chat
        if not self.accepts(chat):
            change=update.my_chat_member
            if change and change.new_chat_member.status not in ('left','kicked'):
                await self._notify(chat.id,change.from_user)
            raise ApplicationHandlerStop


class TelegraphEditor:
    def __init__(self,service):
        self.s=service
        self.dir=Path(service.config.data_dir)/'editorial_v622'
        self.account=self.dir/'telegraph_account.json'
        self.covers=self.dir/'covers.json'
        self._token=''
        self.lock=asyncio.Lock()
        self._next=0.0
        self._backoff=0
        self._cover_cache=None
        self._url_cache={}

    def _read_covers(self):
        if self._cover_cache is None:
            try:
                raw=json.loads(self.covers.read_text(encoding='utf-8'))
                self._cover_cache={str(k):v for k,v in raw.items() if isinstance(v,str) and public_url(v)}
            except (OSError,ValueError,TypeError):self._cover_cache={}
        return self._cover_cache

    def get_cover(self,chat_id):
        return self._read_covers().get(str(chat_id),'')

    def set_cover(self,chat_id,url):
        if url and not public_url(url):raise ValueError('A public HTTPS image URL is required.')
        covers=dict(self._read_covers())
        if url:covers[str(chat_id)]=url
        else:covers.pop(str(chat_id),None)
        self.dir.mkdir(parents=True,exist_ok=True)
        target=self.covers.with_suffix('.tmp')
        if target.is_symlink() or self.covers.is_symlink():raise ValueError('Symlink refused')
        target.write_text(json.dumps(covers,ensure_ascii=False),encoding='utf8')
        os.chmod(target,0o600)
        os.replace(target,self.covers)
        self._cover_cache=covers

    async def _api(self,route,data):
        from .network_safety import public_client
        import httpx
        async with public_client(timeout=httpx.Timeout(18,connect=8)) as client:
            response=await client.post('https://api.telegra.ph/'+route,data=data)
            response.raise_for_status()
            raw=response.json()
            if not isinstance(raw,dict) or not raw.get('ok'):
                raise SourceUnavailable('Telegraph rejected the page: '+str(raw.get('error','invalid response'))[:90])
            return raw['result']

    async def _access(self):
        if self._token:return self._token
        if self.account.is_file() and not self.account.is_symlink():
            try:
                token=json.loads(self.account.read_text()).get('access_token','')
                if token:self._token=token;return token
            except (OSError,ValueError,TypeError):pass
        result=await self._api('createAccount',{'short_name':'MediaGuardEditorial','author_name':'MediaGuard'})
        token=result.get('access_token')
        if not isinstance(token,str) or len(token)<10:raise SourceUnavailable('Telegraph access token unavailable')
        self.dir.mkdir(parents=True,exist_ok=True)
        path=self.account.with_suffix('.tmp')
        path.write_text(json.dumps({'access_token':token}),encoding='utf-8')
        os.chmod(path,0o600);os.replace(path,self.account)
        self._token=token
        return token

    async def publish(self,chat_id,kind,title,body,source,credit=''):
        if not source or not public_url(source):raise SourceUnavailable('A valid original source is required')
        cover=self.get_cover(chat_id)
        title=_safe_label(title) or 'Publication'
        nodes=[]
        if cover:nodes.append({'tag':'figure','children':[{'tag':'img','attrs':{'src':cover}}]})
        nodes.append({'tag':'h3','children':[title]})
        for para in re.split(r'\n\s*\n',str(body or '')):
            para=_shorten(para,1800)
            if para:nodes.append({'tag':'p','children':[para]})
        if credit:nodes.append({'tag':'p','children':['Source: '+_safe_label(credit)]})
        nodes.append({'tag':'p','children':[{'tag':'a','attrs':{'href':source},
                       'children':['Read the original publication']}]})
        raw=json.dumps(nodes,ensure_ascii=False,separators=(',',':'))
        if len(raw.encode('utf-8'))>32000:raise SourceUnavailable('Editorial article exceeds safe Telegraph limit')
        fingerprint=hashlib.sha256((str(chat_id)+kind+raw).encode()).hexdigest()
        if fingerprint in self._url_cache:return self._url_cache[fingerprint]
        async with self.lock:
            if fingerprint in self._url_cache:return self._url_cache[fingerprint]
            now=time.monotonic()
            if now<self._next:
                if self._backoff:raise SourceUnavailable('Telegraph provider cooling down; previous publication preserved')
                await asyncio.sleep(min(4,self._next-now))
            try:
                result=await self._api('createPage',{'access_token':await self._access(),
                   'title':title[:180], 'content':raw, 'return_content':'false'})
                url=result.get('url','')
                if urlsplit(url).hostname!='telegra.ph':raise SourceUnavailable('Unexpected Telegraph publication URL')
            except asyncio.CancelledError:raise
            except Exception as exc:
                self._backoff=min(600,max(10,self._backoff*2))
                self._next=time.monotonic()+self._backoff
                raise SourceUnavailable('Telegraph publication unavailable; previous message preserved') from exc
            self._backoff=0
            self._next=time.monotonic()+2
            if len(self._url_cache)>200:self._url_cache.clear()
            self._url_cache[fingerprint]=url
            return url


class VideoPrefetch:
    """At most two in-flight downloads, three 20 MB prepared videos, short TTL."""
    def __init__(self,service):
        self.s=service
        self.ready={}
        self.tasks={}
        self.failed_until={}
        self.slots=asyncio.Semaphore(2)
        self.last_scan=0

    async def _download(self,chat_id):
        async with self.slots:
            try:
                data=await asyncio.wait_for(self.s.automation.content.videos(chat_id,'news'),timeout=230)
                if data.get('kind')=='video' and len(data.get('raw',b''))<=20*1024*1024:
                    self.ready[chat_id]=(time.monotonic()+420,data)
            except asyncio.CancelledError:raise
            except Exception as exc:
                self.failed_until[chat_id]=time.monotonic()+180
                await self.s.errors.record('videonews_prefetch',exc,chat_id)
            finally:
                self.tasks.pop(chat_id,None)

    async def scan(self):
        now=time.monotonic()
        if now-self.last_scan<15:return
        self.last_scan=now
        self.ready={cid:item for cid,item in self.ready.items() if item[0]>now}
        self.tasks={cid:t for cid,t in self.tasks.items() if not t.done()}
        if len(self.ready)+len(self.tasks)>=3:return
        rows=await self.s.db.query("SELECT c.chat_id,c.next_at FROM content_settings c JOIN groups g ON g.chat_id=c.chat_id WHERE c.kind='videonews' AND c.enabled=1 AND g.active=1 AND c.next_at BETWEEN ? AND ? ORDER BY c.next_at LIMIT 3", (time.time()+20,time.time()+190))
        for row in rows:
            cid=row['chat_id']
            if hasattr(self.s,'group_guard') and cid not in self.s.group_guard.allowed:continue
            if cid in self.tasks or cid in self.ready or self.failed_until.get(cid,0)>now:continue
            self.tasks[cid]=asyncio.create_task(self._download(cid),name=f'videonews_prefetch:{cid}')
            if len(self.tasks)+len(self.ready)>=3:break

    async def take(self,chat_id):
        item=self.ready.pop(chat_id,None)
        if item and item[0]>time.monotonic():return item[1]
        task=self.tasks.get(chat_id)
        if task:
            try:await asyncio.wait_for(asyncio.shield(task),timeout=12)
            except (asyncio.TimeoutError,Exception):pass
        item=self.ready.pop(chat_id,None)
        if item and item[0]>time.monotonic():return item[1]
        return await self.s.automation.content.videos(chat_id,'news')

    async def close(self):
        tasks=list(self.tasks.values())
        for task in tasks:task.cancel()
        if tasks:await asyncio.gather(*tasks,return_exceptions=True)
        self.tasks.clear();self.ready.clear()


class EditorialDelivery:
    def __init__(self,service,handlers):
        self.s=service
        self.h=handlers
        self.editor=TelegraphEditor(service)
        self.prefetch=VideoPrefetch(service)
        self.locks=defaultdict(asyncio.Lock)
        self._feed_cooldown={}

    async def article(self,chat_id,kind,title,body,source,key,credit='',thread=None,
                      video=None,caption=None,allow_disabled=False):
        async with self.locks[(chat_id,kind)]:
            group=await self.s.db.group(chat_id)
            if not group or not group['active']:return False
            if hasattr(self.s,'group_guard') and chat_id not in self.s.group_guard.allowed:return False
            if kind=='news' and not allow_disabled and not group['news_enabled']:return False
            if key in await self.s.publications.seen(chat_id,kind):return False
            url=await self.editor.publish(chat_id,kind,title,body,source,credit)
            markup=InlineKeyboardMarkup([[button('View',url=url)]])
            old=await self.s.db.query('SELECT message_ids FROM publication_state WHERE chat_id=? AND kind=?',(chat_id,kind),one=True)
            old_ids=[]
            if old:
                try:old_ids=json.loads(old['message_ids'])
                except (TypeError,ValueError):pass
            ids=[]
            try:
                if video is None:
                    # An almost invisible hyperlink triggers a Telegraph preview
                    # while the actual content is shown in the preview card.
                    text=f'<a href="{html.escape(url,quote=True)}">·</a>'
                    msg=await self.s.bot.send_message(chat_id,text,parse_mode='HTML',
                        link_preview_options=LinkPreviewOptions(is_disabled=False,url=url,
                                        prefer_large_media=True,show_above_text=True),
                        reply_markup=markup,message_thread_id=thread)
                else:
                    from telegram import InputFile
                    raw=video['raw']
                    msg=await self.s.bot.send_video(chat_id,video=InputFile(raw,filename='video_news.mp4'),
                        caption=_safe_label(caption or title),supports_streaming=True,
                        reply_markup=markup,message_thread_id=thread,
                        write_timeout=90,read_timeout=60)
                ids.append(msg.message_id)
                await self.s.publications.commit(chat_id,kind,ids,key,
                         pin_id=msg.message_id if kind=='news' else None)
            except BaseException:
                await self.s.publications.rollback_sent(chat_id,ids)
                raise
            # Immediate best-effort removal (existing cleanup queue is backup).
            for old_id in old_ids:
                if old_id not in ids:
                    try:await self.s.bot.delete_message(chat_id,old_id)
                    except (TelegramError,ValueError):pass
            return True

    async def publish_news(self,chat_id,item,manual=False):
        summary=_shorten(item.summary or item.title,1800)
        title=await self.s.translator.to_pt(item.title,item.language) if item.language!='pt' else item.title
        text=(await self.s.translator.to_pt(summary,item.language) if item.language!='pt' else summary)
        cfg=await self.s.db.query("SELECT thread_id FROM content_settings WHERE chat_id=? AND kind='news'",(chat_id,),one=True)
        stamp=datetime.fromtimestamp(item.published,timezone.utc).strftime('%d %b %Y, %H:%M UTC')
        return await self.article(chat_id,'news',title,text,item.link,item.key,
             item.source+' · '+stamp,thread=cfg['thread_id'] if cfg else None,allow_disabled=manual)

    async def _encyclopedia(self,chat_id,kind):
        from .online_content import TextPost, content_key
        # Original approved encyclopaedia source first, then two official
        # language mirrors. Failure of one site never blocks all mirrors.
        try:return await self.s.automation.content.encyclopedia(chat_id,kind)
        except asyncio.CancelledError:raise
        except Exception as first:
            await self.s.errors.record('content_'+kind,first,chat_id)
        seen=await self.s.publications.seen(chat_id,kind)
        for lang in ('pt','en','es'):
            try:
                response=await self.s.web.json(f'https://{lang}.wikipedia.org/w/api.php',
                    params={'action':'query','format':'json','formatversion':2,
                           'generator':'random','grnnamespace':0,'grnlimit':8,
                           'prop':'extracts|info','explaintext':1,'exchars':2500,'inprop':'url'},limit=1_200_000)
                pages=response.get('query',{}).get('pages',[])
                if not isinstance(pages,list):continue
                random.SystemRandom().shuffle(pages)
                for page in pages:
                    title=page.get('title',''); body=page.get('extract',''); url=page.get('fullurl','')
                    key=content_key(title)
                    if len(body)>180 and public_url(url) and key not in seen:
                        return TextPost(title,_shorten(body,2100),url,key,'Wikipedia '+lang.upper()+' | CC BY-SA')
            except asyncio.CancelledError:raise
            except Exception as exc:
                await self.s.errors.record('encyclopedia_'+lang,exc,chat_id)
        raise SourceUnavailable('No suitable encyclopedia entry from available sources')

    async def editorial(self,chat_id,kind,scheduled=False):
        if not await self.s.automation.active(chat_id,kind,scheduled):return False
        cfg=await self.s.automation.settings(chat_id,kind)
        thread=cfg['thread_id']
        if kind=='videonews':
            data=await self.prefetch.take(chat_id)
            if data.get('kind')!='video' or not data.get('url') or not public_url(data['url']):
                raise SourceUnavailable('Invalid sourced video news')
            title=_safe_label(data.get('title') or 'Video news')
            result=await self.article(chat_id,kind,title,
                'Video news report. Open the original source for complete coverage.',
                data['url'],data['key'],_safe_label(data.get('author','')),
                thread=thread,video=data,caption=title)
            if result:
                try:self.s.automation.content.mark_video_published(chat_id,data)
                except Exception as exc:await self.s.errors.record('videonews_history',exc,chat_id)
            return result
        if kind in ('headlines','cyber','science'):
            data=await self.s.briefs.brief(chat_id,kind)
        elif kind=='history':
            data=await self.s.briefs.on_this_day(chat_id)
        else:
            data=await self._encyclopedia(chat_id,kind)
        return await self.article(chat_id,kind,data.title,data.text,data.url,data.key,
                                  data.credit,thread=thread)

    async def send_instant(self,update,context):
        cmd=update.effective_message.text.split()[0].split('@')[0][1:].lower()
        kind=INSTANT_KIND[cmd]
        cid=await self.h.admin_group(update)
        if not self.s.gate.allow(('editorial_manual',cid,kind),1,20):
            raise ValueError('Please allow 20 seconds between manual publications.')
        try:
            if kind=='news':
                stories=await self.s.news.refresh()
                seen=await self.s.publications.seen(cid,'news')
                candidate=next((x for x in stories if x.key not in seen),None)
                success=await self.publish_news(cid,candidate,manual=True) if candidate else False
            elif kind in TOPICS:
                success=await self.editorial(cid,kind)
            else:
                success=await self.s.automation.publish(cid,kind)
        except asyncio.CancelledError:raise
        except Exception as exc:
            await self.s.errors.record('instant_'+kind,exc,cid)
            await self.s.bot.send_message(update.effective_chat.id,
                'Source temporarily unavailable. Previous publication preserved.',
                message_thread_id=getattr(update.effective_message,'message_thread_id',None))
            return
        if not success:
            await self.s.bot.send_message(update.effective_chat.id,
                'No new eligible publication is available.',
                message_thread_id=getattr(update.effective_message,'message_thread_id',None))

    async def cover_command(self,update,context):
        cid=await self.h.admin_group(update)
        arg=' '.join(context.args).strip()
        if not arg or arg.casefold()=='status':
            state=self.editor.get_cover(cid)
            await self.s.bot.send_message(update.effective_chat.id,
                ('Cover: '+state) if state else 'Cover: not configured.')
            return
        if arg.casefold() in ('off','remove'):
            self.editor.set_cover(cid,'')
            await self.s.bot.send_message(update.effective_chat.id,'Cover removed.')
            return
        if not public_url(arg):raise ValueError('Use /scover HTTPS_IMAGE_URL, /scover off or /scover status.')
        # Verify actual image bytes, not merely the URL extension.
        raw,headers,_=await self.s.web.bytes(arg,limit=4_000_000)
        valid=(raw.startswith(b'\x89PNG\r\n\x1a\n') or raw.startswith(b'\xff\xd8\xff')
               or raw.startswith(b'RIFF') and raw[8:12]==b'WEBP')
        if not valid:raise ValueError('Cover must be a direct PNG, JPG or WebP image under 4 MB.')
        self.editor.set_cover(cid,arg)
        await self.s.bot.send_message(update.effective_chat.id,'Cover configured.')


def install(app,service,handlers):
    """Install isolated extensions before startup; never change old DB tables."""
    from .automation import Automation
    from .news import News
    from .briefs import Briefs
    from .online_content import OnlineContent
    from .online_content import TextPost
    from .news import Article
    from . import handlers as handlers_module

    extension=EditorialDelivery(service,handlers)
    service.editorial=extension
    guard=GroupGuard(service,handlers_module.OWNER_ID)
    service.group_guard=guard
    LOG.info('Group access allowed: %s',','.join(map(str,sorted(guard.allowed))))

    app.add_handler(MessageHandler(filters.ALL,guard.messages),group=-2)
    app.add_handler(CallbackQueryHandler(guard.callbacks),group=-2)
    app.add_handler(ChatMemberHandler(guard.membership,ChatMemberHandler.MY_CHAT_MEMBER),group=-2)
    for command in IMMEDIATE:
        app.add_handler(CommandHandler(command,extension.send_instant))
    app.add_handler(CommandHandler('scover',extension.cover_command))
    # Register shortcuts in Telegram's administrator command menu as well.
    directory={
        'sfacts':'Publish a sourced fact immediately',
        'sdebate':'Publish a debate topic immediately',
        'sheadlines':'Publish headlines immediately',
        'scyber':'Publish cybersecurity headlines immediately',
        'sscience':'Publish a science story immediately',
        'shistory':'Publish a historical event immediately',
        'svideonews':'Publish a prepared news video immediately',
        'snews':'Publish a sourced news report immediately',
        'sbrain':'Publish a brain quiz immediately',
        'squiz':'Publish a quiz immediately',
        'sphilosophy':'Publish a quote immediately',
        'smemes':'Publish a short video immediately',
        'scover':'Configure Telegraph cover image',
    }
    existing={item[0] for item in handlers_module.ADMIN}
    for name,description in directory.items():
        if name not in existing:handlers_module.ADMIN.append((name,description))

    original_automation_publish=Automation.publish
    async def automation_publish(self,chat_id,kind,*,scheduled=False,difficulty=None,prefer_visual=False):  # MG_QUIZ_MEDIA_GUARD_v62759
        if kind in TOPICS and kind!='news':
            # The per-kind lock is already held by editorial, not by the
            # legacy automation, avoiding nested lock deadlocks.
            return await service.editorial.editorial(chat_id,kind,scheduled)
        return await be47_dispatch(original_automation_publish, self, self, chat_id, kind, scheduled=scheduled, difficulty=difficulty, **_be54_visual_kwargs(original_automation_publish, prefer_visual))
    Automation.publish=automation_publish

    async def news_publish(self,chat_id,article):
        return await service.editorial.publish_news(chat_id,article)
    News.publish=news_publish

    original_brief=Briefs.brief
    async def brief_all(self,chat_id,topic):
        # Original selection first; retry remaining safe feeds, not the same
        # failed publisher repeatedly. Brazilian priorities affect videos only.
        try:return await original_brief(self,chat_id,topic)
        except asyncio.CancelledError:raise
        except SourceUnavailable:pass
        feeds=list(self.feeds[topic]);random.SystemRandom().shuffle(feeds)
        seen=await self.s.publications.seen(chat_id,topic)
        for feed in feeds:
            try:
                articles=await self._articles(feed['url'],feed['name'],feed.get('language','auto'))
                articles.sort(key=lambda item:(item.score(),item.published),reverse=True)
                for item in articles:
                    key=hashlib.sha256(item.link.encode()).hexdigest()[:32]
                    if key in seen:continue
                    from .online_content import TextPost
                    return TextPost(item.title[:150],_shorten(item.summary or item.title,1300),
                                    item.link,key,item.source)
            except asyncio.CancelledError:raise
            except Exception as exc:
                await self.s.errors.record('brief_fallback_'+topic,exc,chat_id)
        raise SourceUnavailable('No unused content from any active source')
    Briefs.brief=brief_all

    original_candidates=OnlineContent._fetch_candidates
    async def prioritized_candidates(self,kind):
        result=await original_candidates(self,kind)
        if kind=='news':
            # Stable bias towards identifiable Brazilian coverage, but retain
            # international reports as fallback when none is available.
            result.sort(key=lambda item:(
                any(token in (str(item.get('title',''))+' '+str(item.get('post',''))).casefold()
                    for token in BRAZIL_SIGNALS),item.get('quality',0)),reverse=True)
        return result
    OnlineContent._fetch_candidates=prioritized_candidates

    original_tick=Automation.tick
    async def improved_tick(self):
        await service.editorial.prefetch.scan()
        return await original_tick(self)
    Automation.tick=improved_tick

    original_run=Automation.run
    async def improved_run(self):
        try:return await original_run(self)
        finally:await service.editorial.prefetch.close()
    Automation.run=improved_run

    return extension
