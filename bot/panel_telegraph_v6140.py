"""Optional Telegraph panel header; never blocks group configuration when unavailable."""
from __future__ import annotations
import asyncio,hashlib,html,json,logging,time
from pathlib import Path
from .xp.telegraph_manager import node
from .xp.card_assets_v6140 import get_cover_url
LOG=logging.getLogger('media_guard.admin.panel')

class PanelTelegraph:
    def __init__(self,service):
        self.s=service
        self.lock=asyncio.Lock()
        self.cache={}

    async def url(self,chat_id,title):
        cover=get_cover_url(self.s.config.data_dir,chat_id,'admin')
        digest=hashlib.sha256((str(chat_id)+title+(cover or '')).encode()).hexdigest()
        key=(chat_id,digest)
        entry=self.cache.get(key)
        if entry and time.monotonic()-entry[1]<3600:return entry[0]
        path=Path(self.s.config.data_dir)/'panel_telegraph'/f'{int(chat_id)}.json'
        try:
            saved=json.loads(path.read_text())
            if saved.get('fingerprint')==digest and saved.get('url','').startswith('https://telegra.ph/'):
                self.cache[key]=(saved['url'],time.monotonic())
                return saved['url']
        except (OSError,ValueError):pass
        async with self.lock:
            pub=self.s.xp.publisher
            blocks=[]
            if cover:blocks.append(node('figure',node('img',src=cover)))
            blocks.extend([node('h3','MediaGuard · Control Center'),
                           node('p',title[:140]),
                           node('p','Manage moderation, scheduled content, media and service health in Telegram.'),
                           node('p','Use the administrator-only buttons under this preview to change settings.')])
            try:
                token=await pub.access_token()
                result=await asyncio.wait_for(pub.request('createPage',{
                    'access_token':token,'title':'MediaGuard · Control Center',
                    'content':json.dumps(blocks,ensure_ascii=False),
                    'return_content':'false'}),timeout=8)
                url=str(result['url'])
                if not url.startswith('https://telegra.ph/'):raise ValueError('bad Telegraph page')
                path.parent.mkdir(parents=True,exist_ok=True)
                tmp=path.with_suffix('.tmp')
                tmp.write_text(json.dumps({'url':url,'fingerprint':digest}))
                tmp.replace(path)
                self.cache[key]=(url,time.monotonic())
                return url
            except Exception as exc:
                LOG.warning('Admin panel Telegraph unavailable | cause=%s',type(exc).__name__)
                return None
