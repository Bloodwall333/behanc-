"""Minimal Telegraph pages containing ONLY public music metadata, no user media."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import tempfile

import httpx

LOG=logging.getLogger('behanc.musictools.telegraph')
TELEGRAPH='https://api.telegra.ph'


def _node(tag: str, text: str, href: str | None = None) -> dict:
    row={'tag':tag, 'children':[text[:500]]}
    if href and re.match(r'^https://[^\s]{4,1000}$',href):
        row['attrs']={'href':href}
    return row


class TelegraphCards:
    def __init__(self, data_dir: Path):
        self.path=Path(data_dir)/'zone'/'telegraph.json'
        self.lock=asyncio.Lock()
        self._token=None

    def _saved(self):
        if self._token:
            return self._token
        if not self.path.is_file() or self.path.is_symlink() or self.path.stat().st_mode & 0o077:
            return None
        try:
            data=json.loads(self.path.read_text('utf8'))
            token=data.get('access_token')
            if isinstance(token,str) and 15<len(token)<256:
                self._token=token
                return token
        except (OSError,ValueError,TypeError):
            return None
        return None

    def _write(self,token: str):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd,tmp=tempfile.mkstemp(dir=self.path.parent,prefix='.telegraph_',text=True)
        try:
            os.fchmod(fd,0o600)
            with os.fdopen(fd,'w',encoding='utf8') as fp:
                json.dump({'access_token':token},fp)
                fp.flush();os.fsync(fp.fileno())
            os.replace(tmp,self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    async def _account(self,client):
        if self._saved():
            return self._token
        async with self.lock:
            if self._saved():
                return self._token
            response=await client.post(TELEGRAPH+'/createAccount',data={'short_name':'BEHANC','author_name':'BEHANC'})
            response.raise_for_status()
            data=response.json()
            token=(data.get('result') or {}).get('access_token') if data.get('ok') else None
            if not isinstance(token,str):
                return None
            self._write(token)
            self._token=token
            return token

    async def create(self,song: dict) -> str | None:
        nodes=[]
        cover=song.get('cover')
        if cover:
            nodes.append({'tag':'figure','children':[{'tag':'img','attrs':{'src':cover}}]})
        nodes.append(_node('h3',song['title']))
        nodes.append(_node('p','Artist: '+song['artist']))
        for key,label in (('album','Album'),('genre','Genre'),('release_date','Released')):
            if song.get(key):
                nodes.append(_node('p',label+': '+song[key]))
        if song.get('shazam'):
            nodes.append({'tag':'p','children':[_node('a','Open on Shazam',song['shazam'])]})
        if song.get('youtube'):
            nodes.append(_node('p','YouTube: similar search result, not verified as identical recording'))
        try:
            async with httpx.AsyncClient(trust_env=False,follow_redirects=False,
                timeout=httpx.Timeout(connect=5,write=5,read=8,pool=3)) as client:
                token=await self._account(client)
                if not token:
                    return None
                res=await client.post(TELEGRAPH+'/createPage',data={
                    'access_token':token,
                    'title':(song['title']+' · '+song['artist'])[:220],
                    'author_name':'BEHANC',
                    'content':json.dumps(nodes,ensure_ascii=False),
                    'return_content':'false',
                })
                res.raise_for_status()
                result=res.json()
                link=(result.get('result') or {}).get('url') if result.get('ok') else None
                if isinstance(link,str) and link.startswith('https://telegra.ph/'):
                    return link
                return None
        except (OSError,httpx.HTTPError,ValueError,TypeError) as exc:
            LOG.info('telegraph card unavailable kind=%s',type(exc).__name__)
            return None
