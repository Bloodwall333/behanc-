"""Official Telegraph API integration with per-page persistence and bounded retries.

The public page contains the configured cover and only statistics explicitly
permitted by participants. Profile pages require opt-in. URLs are not invented.
"""
from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit
from datetime import datetime,timezone

LOG=logging.getLogger('media_guard.xp.telegraph')


def node(tag,*children,**attrs):
    result={'tag':tag}
    if children:result['children']=[c for c in children if c is not None]
    if attrs:result['attrs']=attrs
    return result


def cover_node(url):
    if url:
        return node('figure',node('img',src=url))
    return None


def simple_profile_nodes(stats,history,days,cover='',detailed=False):
    p=stats
    blocks=[cover_node(cover),node('h3','experience profile'),
            node('p',p['name']+ ('  @'+p['username'] if p.get('username') else '')),
            node('p',f"level {p['level']}  ·  {p['xp']} xp  ·  {p['messages']} messages"),
            node('p',f"progress: {p['percent']:.1f}%  ·  {p['xp_remaining']} xp to next level"),
            node('p',f"group ranking: #{p['rank'] or '-'}"),
            node('p',"only messages observed in monitored groups are counted")]
    if detailed:
        active=len(days)
        total=sum(int(d['messages']) for d in days)
        blocks.extend([node('h4','participation history'),
             node('p',f"active days (last 90): {active}  ·  average messages / active day: {round(total/max(1,active),2)}"),
             node('p',f"observed first: {datetime.fromtimestamp(p['first_at'],timezone.utc):%Y-%m-%d}  ·  latest: {datetime.fromtimestamp(p['last_at'],timezone.utc):%Y-%m-%d}"),
             node('p',f"media shared in monitored groups: {p['media']}"),
             node('p',"media categories: "+", ".join(f"{row['kind']} {row['count']}" for row in p.get('media_categories',[]))),
             node('h4','recent levels'),node('ul',*(node('li', f"level {h['level']} · {datetime.fromtimestamp(h['reached_at'],timezone.utc):%Y-%m-%d}") for h in history)),
             node('h4','daily messages'),node('ul',*(node('li',f"{r['day']}: {r['messages']}") for r in days[:15]))])
    return [x for x in blocks if x is not None]


def ranking_nodes(rows,cover='',allowed_ids=None):
    allowed_ids=set(allowed_ids or ())
    lines=[]
    for index,row in enumerate(rows[:10],1):
        label=row['name'] if row['user_id'] in allowed_ids else 'member (private profile)'
        lines.append(node('li',f"#{index}  {label}  ·  level {row['level']}  ·  {row['xp']} xp"))
    return [x for x in [cover_node(cover),node('h3','group experience ranking'),
            node('p','top 10 · observed group messages only'),node('ol',*lines),
            node('p','personal details appear only for participants who opted in')] if x is not None]

class XPGraphPublisher:
    def __init__(self,database,data_dir):
        self.db=database
        self.folder=Path(data_dir)/'xp'
        self.account=self.folder/'telegraph_account.json'
        self.lock=asyncio.Lock()
        self.client=None
        self.token=''
        self.next_at=0.0
        self.backoff=8.0

    async def close(self):
        if self.client:
            await self.client.aclose()
            self.client=None

    async def request(self,route,values):
        import httpx
        from ..network_safety import public_client
        if self.client is None:
            self.client=public_client(timeout=httpx.Timeout(12,connect=6))
        response=await self.client.post('https://api.telegra.ph/'+route,data=values)
        if response.status_code==429:
            raise RuntimeError('provider_rate_limit')
        response.raise_for_status()
        result=response.json()
        if not isinstance(result,dict) or not result.get('ok'):
            reason=(result.get('error') or 'provider_failure') if isinstance(result,dict) else 'provider_failure'
            if 'FLOOD' in reason.upper():
                raise RuntimeError('provider_rate_limit')
            raise RuntimeError('telegraph_'+re.sub(r'[^a-zA-Z_]+','_',reason)[:60])
        return result['result']

    async def access_token(self):
        if self.token:return self.token
        token=os.environ.get('XP_TELEGRAPH_TOKEN','')
        if not token and self.account.exists():
            try:token=json.loads(self.account.read_text()).get('access_token','')
            except (OSError,ValueError):pass
        if token:
            self.token=token
            return token
        self.folder.mkdir(parents=True,exist_ok=True)
        result=await self.request('createAccount',{'short_name':'MediaGuardXP','author_name':'MediaGuard'})
        self.token=result['access_token']
        file=self.account.with_suffix('.tmp')
        file.write_text(json.dumps({'access_token':self.token}),encoding='utf8')
        file.chmod(0o600)
        file.replace(self.account)
        return self.token

    async def publish(self,chat_id,user_id,kind,title,nodes):
        content=json.dumps(nodes,ensure_ascii=False,separators=(',',':'))
        fingerprint=hashlib.sha256(content.encode('utf8')).hexdigest()
        async with self.lock:
            old=await self.db.get_page(chat_id,user_id,kind)
            if old and old['fingerprint']==fingerprint:return old['url']
            delay=self.next_at-time.monotonic()
            if delay>0:
                raise RuntimeError('telegraph_cooldown')
            try:
                token=await self.access_token()
                data={'access_token':token,'title':title[:180], 'content':content,'return_content':'false'}
                if old:
                    data['path']=old['path']
                    result=await self.request('editPage',data)
                else:
                    result=await self.request('createPage',data)
                url=result.get('url','')
                parts=urlsplit(url)
                if parts.hostname!='telegra.ph' or not parts.path.strip('/'):
                    raise RuntimeError('unexpected_telegraph_url')
                await self.db.set_page(chat_id,user_id,kind,url,parts.path.strip('/'),fingerprint)
                self.backoff=8
                self.next_at=time.monotonic()+15  # avoid flooding official Telegraph API
                return url
            except Exception as exc:
                self.next_at=time.monotonic()+self.backoff
                self.backoff=min(900,self.backoff*2)
                LOG.warning('XP Telegraph publication failed: %s',type(exc).__name__)
                raise

async def publish_telegraph_profile(publisher,stats,history,days,cover='',detailed=False):
    return await publisher.publish(stats['chat_id'],stats['user_id'],'profile',
        'experience profile | '+stats['name'][:90],simple_profile_nodes(stats,history,days,cover,detailed))
