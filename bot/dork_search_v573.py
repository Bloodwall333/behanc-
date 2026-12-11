"""MediaGuard Research Desk 5.7.3: public, bounded, multi-index research.

Independent public metadata/search indexes; no credential scraping, CAPTCHA
bypass, private databases, unverifiable synthetic results, or deep-web claims.
Optional licensed/legacy search APIs are activated only with credentials.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import html
import json
import logging
import os
import re
import time
from urllib.parse import quote_plus, urlencode, urlsplit
from xml.etree import ElementTree as StdET
from defusedxml import ElementTree as SafeET
from bs4 import BeautifulSoup

from .public_search_v572 import (PublicSearch, SearchFailure, SearchHit, clean_url,
                                  parse_bing_rss, parse_html_search, dedupe)
from .network_safety import public_https_url

LOG = logging.getLogger('media_guard.dork.research')
MAX_RESULTS = 80
MODES = {'web', 'docs', 'news', 'scholar', 'archives', 'reports', 'profiles', 'all'}
HELP_WORDS = {'help', 'sources', 'status'}
STOPWORDS = {'and','the','for','de','do','da','dos','das','um','uma','com','que','www',
             'how','what','from','about','por','em','a','o','of','to','in','an','on'}


def _plain(value, limit=270):
    value = BeautifulSoup(html.unescape(str(value or '')), 'html.parser').get_text(' ', strip=True)
    value = re.sub(r'[\x00-\x1f\x7f\u200b-\u200f]+', ' ', value)
    return re.sub(r'\s+', ' ', value).strip()[:limit]


def parse_request(args):
    """Accept /dork [deep] [mode] query and /dork [mode] deep query."""
    parts = [str(part).strip() for part in (args or []) if str(part).strip()]
    if not parts:
        raise ValueError('Usage: /dork [deep] [web|docs|news|scholar|archives|reports|profiles|all] query')
    depth, mode = 'standard', 'web'
    if parts and parts[0].lower() in {'deep', 'quick'}:
        depth = parts.pop(0).lower()
    if parts and parts[0].lower() in MODES:
        mode = parts.pop(0).lower()
    if parts and parts[0].lower() in {'deep', 'quick'} and depth == 'standard':
        depth = parts.pop(0).lower()
    query = re.sub(r'\s+', ' ', ' '.join(parts)).strip()
    if not query or len(query) > 180 or any(ord(ch) < 32 for ch in query):
        raise ValueError('Enter a valid search query (1 to 180 characters).')
    return query, mode, depth


def _hit(title, link, description, provider):
    url = clean_url(link)
    title = _plain(title, 190)
    if not url or not title:
        return None
    return SearchHit(title=title, url=url, description=_plain(description, 360), provider=provider)


def parse_ddg_html(raw):
    soup = BeautifulSoup(raw, 'html.parser')
    results = []
    for block in soup.select('.result, .web-result'):
        title = block.select_one('a.result__a, h2 a[href], .result__title a[href]')
        if title is None:
            continue
        link = title.get('href', '')
        if link.startswith('//'):
            link = 'https:' + link
        if urlsplit(link).hostname in {'duckduckgo.com', 'www.duckduckgo.com'}:
            from urllib.parse import parse_qs
            link = parse_qs(urlsplit(link).query).get('uddg', [''])[0]
        snippet = block.select_one('.result__snippet')
        hit = _hit(title.get_text(' ', strip=True), link,
                   snippet.get_text(' ', strip=True) if snippet else '', 'DuckDuckGo')
        if hit:
            results.append(hit)
    return results


def parse_news_rss(raw, source):
    try:
        doc = SafeET.fromstring(raw)
    except StdET.ParseError:
        return []
    results = []
    for item in doc.findall('.//item'):
        title = _plain(item.findtext('title'), 190)
        link = item.findtext('link')
        desc = item.findtext('description')
        hit = _hit(title, link, desc, source)
        if hit:
            results.append(hit)
    return results


def parse_wikipedia(payload):
    rows = (payload.get('query') or {}).get('search') or []
    results = []
    for row in rows[:20]:
        title = _plain(row.get('title'), 160)
        from urllib.parse import quote
        link = 'https://en.wikipedia.org/wiki/' + quote(title.replace(' ', '_'), safe='()_')
        hit = _hit(title, link, row.get('snippet',''), 'Wikipedia')
        if hit:
            results.append(hit)
    return results


def parse_crossref(payload):
    rows = (payload.get('message') or {}).get('items') or []
    results = []
    for row in rows[:25]:
        title = next(iter(row.get('title') or []), '')
        link = row.get('URL') or ''
        authors = ', '.join((_plain((p.get('given','') + ' ' + p.get('family','')).strip(), 80)
                              for p in (row.get('author') or [])[:3]))
        journal = next(iter(row.get('container-title') or []), '')
        year = ((row.get('published') or {}).get('date-parts') or [[None]])[0][0]
        detail = ' · '.join(str(x) for x in (authors, journal, year) if x)
        hit = _hit(title, link, detail, 'Crossref')
        if hit:
            results.append(hit)
    return results


def parse_europepmc(payload):
    rows = (payload.get('resultList') or {}).get('result') or []
    results=[]
    for row in rows[:25]:
        pmcid = row.get('pmcid')
        doi = row.get('doi')
        url = ('https://europepmc.org/articles/' + pmcid if pmcid else
               'https://doi.org/' + doi if doi else
               'https://europepmc.org/article/MED/' + str(row.get('id','')))
        desc = ' · '.join(str(x) for x in (row.get('authorString'),row.get('journalTitle'),row.get('pubYear')) if x)
        hit = _hit(row.get('title'), url, desc, 'Europe PMC')
        if hit:
            results.append(hit)
    return results


def parse_archive(payload):
    rows = ((payload.get('response') or {}).get('docs') or [])
    results=[]
    for row in rows[:30]:
        identifier = row.get('identifier','')
        if not re.fullmatch(r'[A-Za-z0-9._-]{2,150}', str(identifier)):
            continue
        link = 'https://archive.org/details/' + identifier
        title = row.get('title') or identifier
        if isinstance(title, list):
            title = title[0] if title else identifier
        description = row.get('description','')
        if isinstance(description, list):
            description = description[0] if description else ''
        hit = _hit(title, link, description, 'Internet Archive')
        if hit:
            results.append(hit)
    return results


def parse_brave(payload):
    rows = ((payload.get('web') or {}).get('results') or [])
    return [hit for row in rows[:30]
            if (hit := _hit(row.get('title'), row.get('url'),
                            row.get('description'), 'Brave Search'))]


def parse_google_cse(payload):
    return [hit for row in (payload.get('items') or [])[:20]
            if (hit := _hit(row.get('title'), row.get('link'),
                            row.get('snippet'), 'Google Custom Search'))]


def terms(query):
    tokens = re.findall(r'[\w\-]{2,}', query.lower(), flags=re.UNICODE)
    return tuple(dict.fromkeys(x for x in tokens if x not in STOPWORDS))[:14]


def rank(hit, query, mode):
    words = terms(query)
    title, desc, host = hit.title.lower(), hit.description.lower(), (urlsplit(hit.url).hostname or '').lower()
    score = 0
    for term in words:
        if term in title:
            score += 4
        if term in desc:
            score += 2
        if term in host:
            score += 2
    if query.lower() in title:
        score += 8
    if mode in ('docs','reports') and ('.pdf' in hit.url.lower() or 'doi.org' in hit.url):
        score += 4
    if mode == 'archives' and ('archive.org' in host or 'archives' in host):
        score += 5
    if mode == 'scholar' and hit.provider in ('Crossref','Europe PMC'):
        score += 3
    if hit.description:
        score += 1
    return score


def grouped_sources(hits):
    result = {}
    for hit in hits:
        result[hit.provider] = result.get(hit.provider, 0) + 1
    return result


@dataclass(frozen=True)
class ResearchBundle:
    query: str
    mode: str
    depth: str
    hits: tuple[SearchHit, ...]
    providers: tuple[str, ...]
    failed: tuple[str, ...]
    elapsed: float
    generated: str


class ResearchEngine(PublicSearch):
    """Use shared MediaGuard Web for safe, bounded public HTTPS retrieval."""
    def __init__(self, web, **kwargs):
        super().__init__(web=web, **kwargs)
        self._research_slots = asyncio.Semaphore(2)

    async def _get(self, url, *, headers=None, limit=850_000):
        raw, _, _ = await asyncio.wait_for(self.web.bytes(url, headers=headers, limit=limit), timeout=15)
        return raw

    async def _json(self, url, *, headers=None):
        raw = await self._get(url, headers=headers)
        if len(raw) > 850_000:
            raise ValueError('Provider response exceeds limit')
        return json.loads(raw)

    async def _provider(self, key, query):
        encoded = quote_plus(query)
        if key == 'bing':
            return parse_bing_rss(await self._get(f'https://www.bing.com/search?format=rss&q={encoded}&count=25'))
        if key == 'google':
            return parse_html_search(await self._get(f'https://www.google.com/search?q={encoded}&num=30&gbv=1'), 'google')
        if key == 'ddg':
            return parse_ddg_html(await self._get(f'https://html.duckduckgo.com/html/?q={encoded}'))
        if key == 'google_news':
            return parse_news_rss(await self._get(f'https://news.google.com/rss/search?q={encoded}&hl=en-US&gl=US&ceid=US:en'), 'Google News')
        if key == 'wikipedia':
            return parse_wikipedia(await self._json('https://en.wikipedia.org/w/api.php?' + urlencode({
                'action':'query','list':'search','srsearch':query,'srlimit':20,'format':'json'})))
        if key == 'crossref':
            return parse_crossref(await self._json('https://api.crossref.org/works?' + urlencode({
                'query':query,'rows':25,'select':'DOI,URL,title,author,container-title,published'})))
        if key == 'europepmc':
            return parse_europepmc(await self._json('https://www.ebi.ac.uk/europepmc/webservices/rest/search?' + urlencode({
                'query':query,'format':'json','pageSize':25,'resultType':'core'})))
        if key == 'archive':
            # Archive advancedsearch supports Lucene; quote text to constrain parsing.
            q = re.sub(r'["\\]', ' ', query)
            return parse_archive(await self._json('https://archive.org/advancedsearch.php?' + urlencode({
                'q':'title:("' + q + '") OR description:("' + q + '")',
                'fl[]':['identifier','title','description'],'rows':30,'output':'json'}, doseq=True)))
        if key == 'brave':
            secret = os.environ.get('BRAVE_SEARCH_API_KEY','').strip()
            if not secret:
                return []
            return parse_brave(await self._json('https://api.search.brave.com/res/v1/web/search?' + urlencode({
                'q':query,'count':20}), headers={'X-Subscription-Token':secret,
                                                 'Accept':'application/json'}))
        if key == 'google_cse':
            secret = os.environ.get('GOOGLE_CSE_API_KEY','').strip()
            cx = os.environ.get('GOOGLE_CSE_CX','').strip()
            if not secret or not cx:
                return []
            return parse_google_cse(await self._json('https://www.googleapis.com/customsearch/v1?' + urlencode({
                'q':query,'key':secret,'cx':cx,'num':10})))
        raise ValueError('Unknown index')

    def plan(self, query, mode, depth):
        engines = {
            'web': ['bing','google','ddg','wikipedia'],
            'docs': ['bing','google','ddg','archive'],
            'news': ['google_news','bing','google'],
            'scholar': ['crossref','europepmc','bing'],
            'archives': ['archive','bing','google','wikipedia'],
            'reports': ['bing','crossref','archive','google'],
            'profiles': ['bing','google','ddg'],
            'all': ['bing','google','ddg','wikipedia','crossref','archive','google_news','europepmc'],
        }[mode]
        if mode in ('web','docs','reports','profiles','all'):
            if os.getenv('BRAVE_SEARCH_API_KEY','').strip():
                engines.insert(0,'brave')
            if os.getenv('GOOGLE_CSE_API_KEY','').strip() and os.getenv('GOOGLE_CSE_CX','').strip():
                engines.insert(0,'google_cse')
        jobs = [(engine,query) for engine in engines]
        if depth == 'deep':
            expansions = {
                'web': [f'"{query}"', f'{query} filetype:pdf'],
                'docs': [f'"{query}" filetype:pdf', f'{query} filetype:docx'],
                'news': [f'"{query}" latest'],
                'scholar': [f'"{query}" systematic review'],
                'archives': [f'"{query}" archive'],
                'reports': [f'"{query}" report pdf'],
                'profiles': [f'"{query}" official profile'],
                'all': [f'"{query}"', f'{query} filetype:pdf'],
            }[mode]
            for extra in expansions:
                jobs.append(('bing' if mode != 'scholar' else 'crossref', extra))
            if mode in ('archives','all'):
                jobs.append(('archive',query))
        if depth == 'quick':
            jobs = jobs[:2]
        # Avoid repeated identical work; immutable sequence for testability.
        return tuple(dict.fromkeys(jobs))[:13]

    async def research(self, query, mode='web', depth='standard'):
        if mode not in MODES or depth not in {'standard','quick','deep'}:
            raise ValueError('Invalid research mode or depth.')
        started = time.monotonic()
        jobs = self.plan(query, mode, depth)
        semaphore = asyncio.Semaphore(3)
        async def fetch(provider, text):
            async with semaphore:
                try:
                    result = await asyncio.wait_for(self._provider(provider, text), 16)
                    return provider, result[:30], None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.info('Research index %s unavailable: %s', provider, type(exc).__name__)
                    return provider, [], type(exc).__name__
        async with self._research_slots:
            results = await asyncio.gather(*(fetch(provider, phrase) for provider,phrase in jobs))
        combined, success, failed = [], [], []
        for provider, rows, error in results:
            if rows:
                combined.extend(rows)
                success.append(provider)
            elif error:
                failed.append(provider)
        # Normalize exact URL matches across indexes; order by relevance, never fabricate hits.
        cleaned = dedupe(combined, limit=500)
        ranked = sorted(enumerate(cleaned), key=lambda item: (-rank(item[1],query,mode),item[0]))
        hits = tuple(hit for _,hit in ranked[:MAX_RESULTS])
        return ResearchBundle(query,mode,depth,hits,tuple(dict.fromkeys(success)),
                              tuple(dict.fromkeys(failed)),round(time.monotonic()-started,2),
                              datetime.now(timezone.utc).strftime('%d %b %Y, %H:%M UTC'))

    async def publish_bundle(self, bundle, cover_url=None):
        """Report is best-effort; no cover required; no false success assertions."""
        if not bundle.hits:
            raise SearchFailure('No indexed public results available.')
        cover = cover_url if cover_url and public_https_url(cover_url) else None
        nodes = build_telegraph_nodes(bundle, cover)
        token = await self._token()
        async with self._publishing_lock:
            data = {'access_token':token,'title':('Research | ' + bundle.query)[:120],
                    'author_name':'MediaGuard','content':json.dumps(nodes,ensure_ascii=False)}
            while len(data['content'].encode('utf-8')) > 51_000 and len(nodes) > 6:
                nodes.pop()
                data['content'] = json.dumps(nodes,ensure_ascii=False)
            page = await self._api('createPage',data)
            url = page.get('url','')
            if not url.startswith('https://telegra.ph/'):
                raise SearchFailure('Publisher returned an unexpected report URL.')
            return url


def build_telegraph_nodes(bundle, cover=None):
    nodes=[]
    if cover:
        nodes.append({'tag':'figure','children':[{'tag':'img','attrs':{'src':cover}}]})
    nodes.extend([
        {'tag':'h3','children':[f'Research desk · {bundle.query[:160]}']},
        {'tag':'p','children':[f'{len(bundle.hits)} public-index references · {bundle.mode} · {bundle.generated}']},
        {'tag':'p','children':['Search-engine metadata is not independent verification. Only public sources are listed.']},
    ])
    for index,hit in enumerate(bundle.hits,1):
        nodes.append({'tag':'h4','children':[f'{index:02d}. {hit.title[:160]}']})
        nodes.append({'tag':'p','children':[{'tag':'a','attrs':{'href':hit.url},'children':[hit.url[:180]]}]})
        if hit.description:
            nodes.append({'tag':'p','children':[hit.description[:300]]})
        nodes.append({'tag':'p','children':[f'Source index: {hit.provider}']})
    return nodes
