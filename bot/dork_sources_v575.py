"""MediaGuard V5.7.5 keyless research sources. No paid/API-key search integration.

Optional SEARXNG_URL must be a trusted self-hosted or expressly permitted public instance.
All HTTP traffic is mediated by the existing MediaGuard SSRF-guarded Web service.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
import importlib.util
import json
import logging
import os
import re
import time
from urllib.parse import urlencode, urlsplit

from bs4 import BeautifulSoup
from defusedxml import ElementTree as SafeET

from . import dork_search_v573 as old
from .public_search_v572 import SearchHit, clean_url, dedupe
from .network_safety import public_https_url

LOG = logging.getLogger('media_guard.research.keyless')
MAX_ITEMS = 80
MAX_ENRICH = 5
# Preserve legacy parse_request compatibility, without changing any source file.
old.MODES.update({'code', 'datasets', 'books'})


def plain(value, maximum=350):
    return old._plain(value, maximum)


def hit(title, url, description, provider):
    dest = clean_url(url)
    title = plain(title, 180)
    if not title or not dest:
        return None
    return SearchHit(title, dest, plain(description, 440), provider)


def parse_github(payload):
    output = []
    for row in payload.get('items', [])[:20]:
        if not isinstance(row, dict):
            continue
        owner = (row.get('owner') or {}).get('login', '')
        info = ' · '.join(str(x) for x in (
            row.get('language'), f'{row.get("stargazers_count", 0)} stars',
            row.get('description')) if x)
        item = hit(row.get('full_name') or row.get('name'),row.get('html_url'),
                   (f'{owner} · '+info) if owner else info, 'GitHub repositories')
        if item:
            output.append(item)
    return output


def parse_openalex(payload):
    output = []
    for row in payload.get('results', [])[:20]:
        if not isinstance(row, dict):
            continue
        location = row.get('best_oa_location') or row.get('primary_location') or {}
        url = (location.get('landing_page_url') or row.get('doi') or row.get('id') or '')
        authors = ', '.join(a.get('author',{}).get('display_name','')
                            for a in row.get('authorships',[])[:2])
        details = ' · '.join(str(x) for x in (authors, row.get('publication_year'),
                            f'{row.get("cited_by_count", 0)} citations') if x)
        item = hit(row.get('display_name') or row.get('title'),url,details,'OpenAlex')
        if item:
            output.append(item)
    return output


def parse_openlibrary(payload):
    output=[]
    for row in payload.get('docs',[])[:20]:
        key=str(row.get('key',''))
        if not re.fullmatch(r'/works/OL\d+W',key):
            continue
        authors=', '.join(str(x) for x in (row.get('author_name') or [])[:3])
        desc = ' · '.join(str(x) for x in (authors,row.get('first_publish_year')) if x)
        item=hit(row.get('title'), 'https://openlibrary.org'+key, desc, 'Open Library')
        if item:
            output.append(item)
    return output


def parse_stackexchange(payload):
    output=[]
    for row in payload.get('items',[])[:20]:
        detail = ' · '.join(str(x) for x in (f'{row.get("score",0)} votes',
                           f'{row.get("answer_count",0)} answers') if x)
        item=hit(row.get('title'),row.get('link'),detail,'Stack Overflow')
        if item:
            output.append(item)
    return output


def parse_arxiv(raw):
    try:
        document=SafeET.fromstring(raw)
    except SafeET.ParseError:
        return []
    ns={'atom':'http://www.w3.org/2005/Atom'}
    output=[]
    for row in document.findall('atom:entry',ns)[:20]:
        link=row.findtext('atom:id','',ns)
        title=row.findtext('atom:title','',ns)
        abstract=row.findtext('atom:summary','',ns)
        item=hit(title,link,abstract,'arXiv')
        if item:
            output.append(item)
    return output


def parse_searxng(payload):
    output=[]
    for row in payload.get('results',[])[:30]:
        src='SearXNG'
        detail=row.get('content') or row.get('description') or ''
        item=hit(row.get('title'),row.get('url'),detail,src)
        if item:
            output.append(item)
    return output


def extract_public_snippet(raw):
    """Strictly article metadata and small readable excerpt, never scripts/forms."""
    if b'\x00' in raw[:3000] or not raw.lstrip()[:200].startswith((b'<',b'\xef\xbb\xbf<')):
        return ''
    soup=BeautifulSoup(raw[:430000],'html.parser')
    if not soup.find('html') and not soup.find('article'):
        return ''
    meta=soup.select_one('meta[property="og:description"],meta[name="description"]')
    candidate=meta.get('content','') if meta else ''
    for tag in soup(['script','style','form','nav','footer','header','aside','noscript']):
        tag.decompose()
    main=soup.select_one('article, main') or soup.body
    if not candidate and main:
        paragraphs=[tag.get_text(' ',strip=True) for tag in main.select('p')[:12]]
        candidate=next((p for p in paragraphs if len(p)>90), '')
    return plain(candidate,370)


def friendly_suggestion(query,mode):
    if len(query)>140:
        return 'Shorter phrases tend to match more indexes.'
    if mode=='code':
        return 'Try a repository name, framework or programming language.'
    if mode=='scholar':
        return 'Try the English scientific term or the publication title.'
    return 'Try a shorter phrase, quotation marks, site:example.org or filetype:pdf.'


class KeylessResearchEngine(old.ResearchEngine):
    """Extend V5.7.4 research engine while disabling API-key providers entirely."""
    def __init__(self, web, **kwargs):
        super().__init__(web, **kwargs)
        self._github_lock = asyncio.Lock()
        self._github_next = 0.0
        self._searxng_base = configured_searxng()

    def plan(self,query,mode,depth):
        plans={
          'web':['bing','google','ddg','wikipedia'],
          'docs':['bing','google','ddg','archive'],
          'news':['google_news','bing','google'],
          'scholar':['crossref','europepmc','openalex','arxiv'],
          'archives':['archive','bing','google','wikipedia'],
          'reports':['bing','crossref','archive','google'],
          'profiles':['bing','google','ddg'],
          'all':['bing','google','ddg','wikipedia','archive','crossref','europepmc','openalex','google_news'],
          'code':['github','bing','ddg'],
          'datasets':['github','archive','openalex','bing'],
          'books':['openlibrary','archive','google','bing'],
        }
        if mode not in plans:
            raise ValueError('Unknown research mode')
        engines=list(plans[mode])
        if self._searxng_base and mode in ('web','docs','reports','profiles','all','code','datasets'):
            engines.append('searxng')
        jobs=[(engine,query) for engine in engines]
        if depth=='deep':
            expansions={
              'web':[f'"{query}"', f'{query} filetype:pdf'],
              'docs':[f'"{query}" filetype:pdf', f'{query} filetype:docx'],
              'news':[f'"{query}" latest'],
              'scholar':[f'"{query}" review'],
              'archives':[f'"{query}" archive'],
              'reports':[f'"{query}" report pdf'],
              'profiles':[f'"{query}" official'],
              'all':[f'"{query}"', f'{query} filetype:pdf'],
              'code':[f'"{query}" github'],
              'datasets':[f'"{query}" dataset'],
              'books':[f'"{query}" books'],
            }
            extra=expansions[mode]
            web_engine='crossref' if mode=='scholar' else 'bing'
            jobs.extend((web_engine,term) for term in extra)
            if mode=='all':
                jobs += [('github',query),('openlibrary',query)]
        if depth=='quick':
            jobs=jobs[:2]
        # Bounded work, no public-instance cycling or parallel retries of denied endpoints.
        return tuple(dict.fromkeys(jobs))[:14]

    async def _provider(self,key,query):
        if key in ('brave','google_cse'):
            raise ValueError('Paid and credential-gated providers are disabled in V5.7.5.')
        if key=='github':
            # Github's anonymous search quota is small, avoid rapid repeated calls.
            async with self._github_lock:
                now=time.monotonic()
                if now<self._github_next:
                    return []
                self._github_next=now+10
            payload=await self._json('https://api.github.com/search/repositories?'+urlencode({
                'q':query,'per_page':20}),
                headers={'Accept':'application/vnd.github+json'})
            return parse_github(payload)
        if key=='openalex':
            return parse_openalex(await self._json('https://api.openalex.org/works?'+urlencode({
                'search':query,'per_page':20,
                'select':'id,title,doi,publication_year,cited_by_count,best_oa_location'})))
        if key=='openlibrary':
            return parse_openlibrary(await self._json('https://openlibrary.org/search.json?'+urlencode({
                'q':query,'limit':20,'fields':'key,title,author_name,first_publish_year'})))
        if key=='arxiv':
            # One query per research, no paging; comply with recommended arXiv politeness.
            raw=await self._get('https://export.arxiv.org/api/query?'+urlencode({
                'search_query':'all:'+re.sub(r'["\\]',' ',query),
                'start':0,'max_results':15,'sortBy':'relevance'}),limit=850000)
            return parse_arxiv(raw)
        if key=='searxng':
            if not self._searxng_base:
                return []
            return parse_searxng(await self._json(self._searxng_base+'/search?'+urlencode({
                'q':query,'format':'json','pageno':1})))
        return await super()._provider(key,query)

    async def research(self,query,mode='web',depth='standard'):
        bundle=await super().research(query,mode,depth)
        if depth!='deep' or not bundle.hits:
            return bundle
        selected=list(bundle.hits)
        # Bounded, optional single-hop extraction to provide richer descriptions.
        indexes=[i for i,row in enumerate(selected) if (not row.description or len(row.description)<100)
                 and row.provider in {'Google index','Bing index','DuckDuckGo','GitHub repositories'}
                 and public_https_url(row.url)][:MAX_ENRICH]
        async def enrich(index):
            row=selected[index]
            try:
                raw, headers, _ = await asyncio.wait_for(self.web.bytes(row.url,limit=430000),timeout=8)
                ctype=str(headers.get('content-type','')).lower()
                if ctype and not ('text/html' in ctype or 'application/xhtml+xml' in ctype):
                    return index,None
                info=extract_public_snippet(raw)
                return index,info if len(info)>len(row.description)+25 else None
            except asyncio.CancelledError:
                raise
            except Exception:
                return index,None
        enriched=await asyncio.gather(*(enrich(index) for index in indexes))
        for index,desc in enriched:
            if desc:
                selected[index]=replace(selected[index],description=desc)
        return replace(bundle,hits=tuple(selected))


def configured_searxng():
    value=os.environ.get('SEARXNG_URL','').strip().rstrip('/')
    if not value or not public_https_url(value):
        return None
    parsed=urlsplit(value)
    if parsed.query or parsed.fragment or parsed.username or parsed.password or parsed.path not in ('','/'):
        return None
    return value
