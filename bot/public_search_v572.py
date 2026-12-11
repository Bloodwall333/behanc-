"""Self-contained, public, keyless search and Telegraph reporting.

No login, CAPTCHA bypass, port scanning, private-profile lookup, deep crawling,
Google API key, or paid search service is needed. HTML sources may refuse bots;
RSS is tried first, and errors are visible rather than invented search results.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import html
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import hashlib
from urllib.parse import quote_plus, urlparse, parse_qs, unquote, urljoin
from defusedxml import ElementTree as ET

from bs4 import BeautifulSoup
from .config import ROOT
from .network_safety import public_https_url
from .web import Web

LOG = logging.getLogger('media_guard.dork')
MAX_ITEMS = 35
MAX_QUERY = 140

class SearchFailure(RuntimeError):
    pass

@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    description: str = ''
    provider: str = ''


def parse_args(args):
    """/dork [web|docs|profiles|news|reports|scholar|all] KEYWORD."""
    args = [str(a).strip() for a in args]
    options = {'web', 'docs', 'profiles', 'news', 'reports', 'scholar', 'all'}
    if not args:
        raise ValueError('Usage: /dork KEYWORD | /dork docs KEYWORD | /dork all KEYWORD')
    mode = args[0].lower() if args[0].lower() in options else 'web'
    terms = args[1:] if args[0].lower() in options else args
    query = re.sub(r'\s+', ' ', ' '.join(terms)).strip()
    if not query:
        raise ValueError('Provide a keyword after /dork.')
    if len(query) > MAX_QUERY:
        raise ValueError(f'The search must be at most {MAX_QUERY} characters.')
    if any(ord(ch) < 32 for ch in query):
        raise ValueError('Invalid control character in query.')
    return query, mode


def prepared_queries(query, mode):
    if mode == 'docs':
        return [f'{query} filetype:pdf', f'{query} filetype:docx']
    if mode == 'reports':
        return [f'{query} report pdf', f'{query} statistics']
    if mode == 'profiles':
        return [f'{query} public profile']
    if mode == 'scholar':
        return [f'{query} research paper', f'{query} academic']
    if mode == 'news':
        return [query]
    if mode == 'all':
        return [query, f'{query} filetype:pdf', f'{query} public profile', f'{query} report']
    return [query]


def clean_url(value):
    value = html.unescape(value or '').strip()
    if value.startswith('//'):
        value = 'https:' + value
    parsed = urlparse(value)
    # Bing tracking and Google redirector are not valid research citations.
    if parsed.hostname and parsed.hostname.endswith('google.com') and parsed.path == '/url':
        value = parse_qs(parsed.query).get('q', [''])[0]
    parsed = urlparse(value)
    if not public_https_url(value) or parsed.username or parsed.password or len(value) > 2000:
        return None
    if parsed.hostname in {'bing.com', 'www.bing.com', 'google.com', 'www.google.com', 'news.google.com'} and parsed.path in {'/search', '/url'}:
        return None
    return value


def parse_bing_rss(raw):
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise SearchFailure('Search provider returned invalid RSS.') from exc
    hits = []
    for node in root.findall('.//item'):
        title = re.sub(r'\s+', ' ', html.unescape(node.findtext('title') or '')).strip()
        url = clean_url(node.findtext('link') or '')
        description = BeautifulSoup(node.findtext('description') or '', 'html.parser').get_text(' ', strip=True)
        if url and title:
            hits.append(SearchHit(title[:180], url, description[:450], 'Bing index'))
    return hits


def parse_html_search(raw, engine):
    soup = BeautifulSoup(raw, 'html.parser')
    hits = []
    if engine == 'bing':
        entries = soup.select('li.b_algo')
        for item in entries:
            a = item.select_one('h2 a[href]')
            if not a:
                continue
            link = clean_url(a.get('href'))
            if link:
                desc = item.select_one('.b_caption p') or item.select_one('p')
                hits.append(SearchHit(a.get_text(' ', strip=True)[:180], link,
                                      desc.get_text(' ', strip=True)[:450] if desc else '', 'Bing index'))
    elif engine == 'google':
        for heading in soup.select('h3'):
            a = heading.find_parent('a', href=True)
            if not a:
                continue
            url = a.get('href', '')
            if url.startswith('/url?'):
                url = 'https://www.google.com' + url
            link = clean_url(url)
            if link:
                hits.append(SearchHit(heading.get_text(' ', strip=True)[:180], link, '', 'Google index'))
    return hits


def dedupe(hits, limit=MAX_ITEMS):
    seen = set()
    out = []
    for item in hits:
        link = clean_url(item.url)
        if not link:
            continue
        key = link.split('#', 1)[0].rstrip('/').lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(SearchHit(item.title, link, item.description, item.provider))
        if len(out) >= limit:
            break
    return out


def as_txt(query, hits, source):
    from datetime import datetime, timezone
    lines = ['MEDIA GUARD | PUBLIC WEB RESEARCH',
             f'Generated (UTC): {datetime.now(timezone.utc).isoformat(timespec="seconds")}',
             f'Keyword: {query}', f'Public index: {source}',
             f'Indexed results returned: {len(hits)}',
             'Note: search index coverage is incomplete; no private sources are queried.', '']
    for n, hit in enumerate(hits, 1):
        lines.extend([f'{n}. {hit.title}', hit.url, f'Summary: {hit.description}', f'Index: {hit.provider}', ''])
    return '\n'.join(lines).encode('utf-8')


def telegraph_nodes(query, hits, source, cover_url=None):
    from datetime import datetime, timezone
    nodes = [{'tag':'p', 'children':[f'Publicly indexed web results for: {query}']},
             {'tag':'p', 'children':[f'{len(hits)} results | {source} | {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC']},
             {'tag':'p', 'children':['Search indexes do not cover the entire internet. Results are unverified links.']}]
    if cover_url and public_https_url(cover_url):
        nodes.insert(0, {'tag':'figure', 'children':[{'tag':'img', 'attrs':{'src':cover_url}},
                                                {'tag':'figcaption', 'children':['MediaGuard Public Research']} ]})
    for n, hit in enumerate(hits[:MAX_ITEMS], 1):
        nodes.append({'tag':'h4', 'children':[f'{n:02d}  {hit.title[:150]}']})
        nodes.append({'tag':'p', 'children':[{'tag':'a', 'attrs':{'href':hit.url}, 'children':[hit.url[:180]]}]})
        if hit.description:
            nodes.append({'tag':'p', 'children':[hit.description[:400]]})
    return nodes


class PublicSearch:
    def __init__(self, *, web=None, account_file=None, cover_file=None):
        self.web = web or Web()
        self._owned_web = web is None
        account = account_file or os.getenv('DORK_ACCOUNT_FILE', '') or (ROOT / 'data' / 'dork_telegraph_account.json')
        self.account_file = Path(account).expanduser()
        cover = cover_file or os.getenv('DORK_COVER_FILE', '') or os.getenv('WELCOME_PHOTO', 'assets/welcome.jpg')
        self.cover_file = Path(cover).expanduser()
        if not self.cover_file.is_absolute():
            self.cover_file = ROOT / self.cover_file
        self._publishing_lock = asyncio.Lock()
        self._search_slots = asyncio.Semaphore(2)

    def cover_file_for(self, chat_id):
        group_file = self.account_file.parent / 'dork_covers' / f'{int(chat_id)}.jpg'
        return group_file if group_file.is_file() else self.cover_file

    async def change_cover(self, chat_id, telegram_photo):
        import os
        folder = self.account_file.parent / 'dork_covers'
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        final = folder / f'{int(chat_id)}.jpg'
        if getattr(telegram_photo, 'file_size', 0) > 5_000_000:
            raise SearchFailure('Cover must be smaller than 5 MB.')
        fd, filename = tempfile.mkstemp(dir=str(folder), prefix='.upload-', suffix='.jpg')
        os.close(fd)
        try:
            f = await telegram_photo.get_file()
            await asyncio.wait_for(f.download_to_drive(custom_path=filename), 35)
            data = await asyncio.to_thread(Path(filename).read_bytes)
            if len(data) > 5_000_000 or len(data) < 64 or not data.startswith(b'\xff\xd8\xff'):
                raise SearchFailure('Invalid JPEG cover image.')
            os.chmod(filename, 0o600)
            os.replace(filename, final)
        finally:
            Path(filename).unlink(missing_ok=True)
        return final

    def remove_cover(self, chat_id):
        path = self.account_file.parent / 'dork_covers' / f'{int(chat_id)}.jpg'
        path.unlink(missing_ok=True)

    async def _upload_cover(self, cover):
        """Optional unofficial Telegraph image upload; never necessary to publish."""
        import httpx
        if not cover.is_file() or cover.stat().st_size > 5_000_000:
            return None
        try:
            data = await asyncio.to_thread(cover.read_bytes)
            if not data.startswith(b'\xff\xd8\xff'):
                return None
            from .network_safety import public_client
            async with public_client(allow_compressed=True, timeout=httpx.Timeout(12, connect=6)) as client:
                response = await client.post('https://telegra.ph/upload',
                    files={'file':('cover.jpg', data, 'image/jpeg')})
            if response.status_code != 200 or len(response.content) > 20_000:
                return None
            rows = response.json()
            if not isinstance(rows, list) or not rows:
                return None
            src = rows[0].get('src', '')
            if not re.fullmatch(r'/file/[0-9A-Za-z._-]{6,150}', src):
                return None
            return 'https://telegra.ph' + src
        except (Exception) as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
            LOG.info('Telegraph image hosting unavailable: %s', type(exc).__name__)
            return None

    async def search(self, query, mode='web'):
        searches = prepared_queries(query, mode)
        all_hits, engines = [], []
        async with self._search_slots:
            for q in searches:
                # RSS is a documented public presentation format, requiring no API key.
                endpoint = f'https://www.bing.com/search?format=rss&q={quote_plus(q)}'
                try:
                    raw, _, _ = await asyncio.wait_for(self.web.bytes(endpoint, limit=700_000), 16)
                    hits = parse_bing_rss(raw)
                    if hits:
                        all_hits.extend(hits)
                        engines.append('Bing RSS')
                except (Exception) as exc:
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    LOG.info('Public RSS search unavailable: %s', type(exc).__name__)
                if len(all_hits) >= MAX_ITEMS:
                    break
            if not all_hits:
                # Public HTML index fallback, without CAPTCHA solving or fingerprint bypass.
                for engine, endpoint in (
                    ('bing', f'https://www.bing.com/search?q={quote_plus(query)}'),
                    ('google', f'https://www.google.com/search?q={quote_plus(query)}&num=20'),
                ):
                    try:
                        raw, _, _ = await asyncio.wait_for(self.web.bytes(endpoint, limit=700_000), 16)
                        hits = parse_html_search(raw, engine)
                        if hits:
                            all_hits.extend(hits)
                            engines.append(engine.title())
                            break
                    except (Exception) as exc:
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        LOG.info('Public HTML search unavailable: %s', type(exc).__name__)
        if not all_hits:
            raise SearchFailure('No indexed results available. Search engines may throttle automated queries; no CAPTCHA bypass is used.')
        return dedupe(all_hits), ' / '.join(dict.fromkeys(engines))

    async def _api(self, method, data):
        import httpx
        from .network_safety import public_client
        # The official Telegraph API accepts form-encoded POST bodies. Search
        # providers do not need API keys; Telegraph creates its own account.
        try:
            async with public_client(allow_compressed=True,
                    timeout=httpx.Timeout(15, connect=8)) as client:
                response = await asyncio.wait_for(client.post(
                    f'https://api.telegra.ph/{method}', data=data), 18)
                if response.status_code != 200 or len(response.content) > 150_000:
                    raise SearchFailure(f'Telegraph HTTP status: {response.status_code}')
                result = response.json()
        except SearchFailure:
            raise
        except (Exception) as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise SearchFailure(f'Telegraph unavailable ({type(exc).__name__}).') from exc
        if not isinstance(result, dict) or not result.get('ok'):
            detail = str(result.get('error', 'invalid response')) if isinstance(result, dict) else 'invalid response'
            raise SearchFailure(f'Telegraph rejected publication: {detail[:100]}')
        return result['result']

    async def _token(self):
        if self.account_file.is_file():
            try:
                content = json.loads(self.account_file.read_text('utf-8'))
                token = content.get('access_token', '')
                if re.fullmatch(r'[a-f0-9]{20,128}', token):
                    return token
            except (OSError, ValueError, TypeError):
                raise SearchFailure('Telegraph account file is invalid; check file permissions and contents.')
        result = await self._api('createAccount', {'short_name':'MediaGuardResearch', 'author_name':'MediaGuard Public Research'})
        token = result.get('access_token', '')
        if not token:
            raise SearchFailure('Telegraph did not provide an access token.')
        await asyncio.to_thread(self._save_token, token)
        return token

    def _save_token(self, token):
        self.account_file.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.account_file.parent, 0o700)
        fd, name = tempfile.mkstemp(prefix='.telegraph-', dir=str(self.account_file.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as file:
                json.dump({'access_token':token}, file)
            os.replace(name, self.account_file)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    async def publish(self, query, hits, source, cover_url=None, *, chat_id=None):
        if not hits:
            raise SearchFailure('No public results to publish.')
        async with self._publishing_lock:
            token = await self._token()
            if not cover_url and os.getenv('DORK_IMAGE_UPLOAD', '1') == '1':
                cover_url = await self._upload_cover(self.cover_file_for(chat_id or 0))
            nodes = telegraph_nodes(query, hits, source, cover_url)
            data = {'access_token':token, 'title':('Research | ' + query)[:120],
                    'author_name':'MediaGuard', 'content':json.dumps(nodes, ensure_ascii=False)}
            # Telegraph's content hard limit is 64 KB.
            while len(data['content'].encode('utf-8')) > 52_000 and len(nodes) > 4:
                nodes.pop()
                data['content'] = json.dumps(nodes, ensure_ascii=False)
            result = await self._api('createPage', data)
            url = result.get('url', '')
            if not url.startswith('https://telegra.ph/'):
                raise SearchFailure('Telegraph returned an unexpected publication URL.')
            return url

    async def close(self):
        if self._owned_web:
            await self.web.close()
