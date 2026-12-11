"""Failure cooldown and fast verified public-media resolution for MediaGuard.

Does not bypass authentication, copy protected content, modify stream bitrate,
or change Telegram Bot API or MTProto media ownership.
"""
import asyncio
import hashlib
import html
import logging
import os
import re
import time
from urllib.parse import urlsplit

LOG=logging.getLogger('media_guard.repair_v6264')


def _nasa_posts(raw, seen):
    from defusedxml import ElementTree as ET
    from bs4 import BeautifulSoup
    from .online_content import TextPost, content_key
    from .web import public_url
    posts=[]
    for item in ET.fromstring(raw).findall('.//item')[:35]:
        def field(n):
            node=item.find(n)
            return (node.text or '').strip() if node is not None else ''
        title=html.unescape(field('title'))[:160]
        link=field('link')
        body=re.sub(r'\s+',' ',BeautifulSoup(field('description'),'html.parser').get_text(' ',strip=True))[:1900]
        host=urlsplit(link).hostname or ''
        key=content_key('nasa:'+link)
        if (len(title)>=12 and len(body)>=90 and key not in seen and
            public_url(link) and (host=='nasa.gov' or host.endswith('.nasa.gov'))):
            posts.append(TextPost(title,body,link,key,'NASA · sourced science article'))
    return posts


def install(service):
    if getattr(service,'_repair_v6264',False):return
    service._repair_v6264=True
    from .link_media import LinkMedia, safe_link
    from .web import public_url,SourceUnavailable
    from .online_content import TextPost
    # Class patch also applies to LargeLinkMedia instantiated for /download.
    if not getattr(LinkMedia.resolve,'_repair_v6264',False):
        original=LinkMedia.resolve
        suffixes={'.mp4':'video/mp4','.webm':'video/webm','.mov':'video/quicktime',
                  '.mkv':'video/x-matroska','.jpg':'image/jpeg','.jpeg':'image/jpeg',
                  '.png':'image/png','.webp':'image/webp'}
        async def resolve_fast(downloader,value,*,referer=None):
            url=safe_link(value)
            ext=os.path.splitext(urlsplit(url).path.lower())[1]
            if ext in suffixes and public_url(url):
                await downloader.s.web.validate(url)
                return url,{'type':suffixes[ext],'size':None},200
            return await original(downloader,value,referer=referer)
        resolve_fast._repair_v6264=True
        LinkMedia.resolve=resolve_fast

    # 20 minutes was a configurable metadata default, not a download crash.
    # Keep the original maximum upload size and source restrictions.
    if not os.environ.get('MUSIC_MAX_DURATION_SECONDS') and getattr(service,'music',None):
        service.music.media.max_duration=max(service.music.media.max_duration,3600)

    # Wikimedia's policy requires a *real* operator contact. Never spoof one.
    original_open=service.web.open
    async def web_open():
        await original_open()
        contact=os.getenv('WIKIMEDIA_CONTACT','').strip()
        if 5<=len(contact)<=160 and ('@' in contact or contact.startswith('https://')):
            service.web.client.headers['User-Agent']=f'MediaGuardBot/6.26.4 ({contact}) httpx'
    service.web.open=web_open

    content=service.automation.content
    original_fact=content.encyclopedia
    async def encyclopedia(chat_id,kind):
        cache=content.source_failure_until
        now=time.monotonic()
        if now>=cache.get('wiki_blocked_6264',0):
            try:return await original_fact(chat_id,kind)
            except asyncio.CancelledError:raise
            except Exception as exc:
                try:
                    import httpx
                    forbidden=(isinstance(exc,httpx.HTTPStatusError) and
                               exc.response.status_code in (403,429))
                except (ImportError,AttributeError):forbidden=False
                cache['wiki_blocked_6264']=now+(7200 if forbidden else 300)
                LOG.warning('Encyclopedia source cooling down (%s)',type(exc).__name__)
        if kind not in ('facts','debate'):
            raise SourceUnavailable('Encyclopedia is temporarily unavailable.')
        if now<cache.get('nasa_blocked_6264',0):
            raise SourceUnavailable('Facts providers are temporarily unavailable.')
        try:
            seen=await service.publications.seen(chat_id,kind)
            data,_,_=await service.web.bytes('https://www.nasa.gov/feed/',limit=1_500_000)
            posts=_nasa_posts(data,seen)
            if not posts:raise SourceUnavailable('NASA feed has no unused sourced articles.')
            return posts[abs(int(chat_id))%len(posts)]
        except asyncio.CancelledError:raise
        except Exception as exc:
            cache['nasa_blocked_6264']=now+7200
            LOG.warning('Sourced fact fallback cooling down (%s)',type(exc).__name__)
            raise SourceUnavailable('Facts sources are unavailable; cooling down.') from exc
    content.encyclopedia=encyclopedia

    # Do not repeat pt/en/es calls after another Wikimedia 403.
    try:
        from .content_delivery_v622 import EditorialDelivery
    except ImportError:
        pass
    else:
        async def editorial_encyclopedia(editorial,chat_id,kind):
            return await editorial.s.automation.content.encyclopedia(chat_id,kind)
        EditorialDelivery._encyclopedia=editorial_encyclopedia

    # An offline source should not flood the GROUP ERROR INDEX each interval.
    scheduler=service.automation
    original_perform=scheduler.perform
    async def perform(row):
        kind,cid=row['kind'],row['chat_id']
        now=time.monotonic()
        cache=content.source_failure_until
        if (kind=='facts' and now<cache.get('wiki_blocked_6264',0)
                and now<cache.get('nasa_blocked_6264',0)):
            delay=min(7200,max(300,min(cache['wiki_blocked_6264'],cache['nasa_blocked_6264'])-now))
            try:
                await service.db.execute('UPDATE content_settings SET next_at=? WHERE chat_id=? AND kind=? AND next_at=?',
                                         (time.time()+delay,cid,kind,row['next_at']))
            finally:scheduler.jobs.pop((cid,kind),None)
            return
        return await original_perform(row)
    scheduler.perform=perform
    LOG.info('MediaGuard v6.26.4 source cooldown and safe public-media fast resolution installed')
