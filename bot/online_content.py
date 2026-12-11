"""Online quizzes, philosophy, encyclopedia, and captionless video discovery."""
from .sqlite_runtime_v62841 import connection as managed_connection41  # MG41_RUNTIME_SHIP
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit, parse_qs
from defusedxml import ElementTree
import asyncio
import hashlib
import json
import os
import random
import re
import sqlite3
import time
import tempfile
import subprocess
import shutil
from pathlib import Path

from bs4 import BeautifulSoup
from .perf_guard_v62720 import bounded_env
from .config import ROOT
from .translation import clean
from .web import SourceUnavailable, public_url
from .video_quality import EDIT_THEMES, edit_quality, news_quality, news_matches_headline, headline_terms, normalized


@dataclass
class OnlineQuiz:
    question: str
    options: list
    correct: int
    difficulty: str
    category: str
    key: str


@dataclass
class TextPost:
    title: str
    text: str
    url: str
    key: str
    credit: str = ''


def content_key(text):
    return hashlib.sha256(str(text).casefold().encode()).hexdigest()[:32]


def check_sources(path=ROOT / 'content_sources.json'):
    data = json.loads(path.read_text(encoding='utf-8'))
    for name in ('wikiquote_api', 'wikipedia_api', 'trivia_api', 'meme_api'):
        if not isinstance(data.get(name), str) or not public_url(data[name]):
            raise ValueError(f'Invalid public HTTPS source: {name}')
    for name in ('philosophers', 'meme_subreddits'):
        items = data.get(name)
        if not isinstance(items, list) or not 1 <= len(items) <= 40 or any(
            not isinstance(x, str) or not 1 <= len(x) <= 100 for x in items
        ):
            raise ValueError(f'Invalid source list: {name}')
    if any(not re.fullmatch(r'[A-Za-z0-9_]+', x) for x in data['meme_subreddits']):
        raise ValueError('Meme sources must be valid subreddit names.')
    return data


class OnlineContent:
    # Search by named subject, not generic edits. Auto-ranked results still require review.
    EDIT_QUERIES = tuple(topic[2] for topic in EDIT_THEMES)
    STOCK_QUERIES = (
        'cinematic dark film', 'football stadium', 'football skills',
        'cinematic city night', 'sports slow motion', 'cinematic cars',
        'movie lighting', 'film noir', 'neon cyberpunk',
        'video editing effects', 'cinematic landscape', 'anime cosplay',
        'technology hacker', 'computer security', 'digital animation',
        'boxing training', 'motorcycle night', 'cinematic portrait',
    )
    NEWS_TERMS = ('cybersecurity', 'cyber attack', 'security breach',
                  'ransomware', 'hacker news', 'technology news',
                  'internet news', 'celebrity news', 'world news')
    VIDEO_RSS = (
        'https://feeds.bbci.co.uk/news/technology/rss.xml',
        'https://feeds.bbci.co.uk/news/world/rss.xml',
        'https://www.bleepingcomputer.com/feed/',
        'https://feeds.arstechnica.com/arstechnica/technology-lab',
        'https://www.nasa.gov/feed/',
        'https://rss.dw.com/rdf/rss-en-all',
        'https://www.theguardian.com/uk/technology/rss',
    )
    MAX_BYTES = bounded_env('MG_SHORT_VIDEO_MB', 32, 20, 45) * 1024 * 1024  # MG_SHORT_VIDEO_MB_62720

    def __init__(self, service, web):
        self.s, self.web = service, web
        self.sources = check_sources()
        self.quiz_pool = {d: deque(maxlen=60) for d in ('random', 'easy', 'medium', 'hard')}
        self.quiz_lock = asyncio.Lock()
        self.trivia_next = 0
        self.quote_pool = deque(maxlen=250)
        self.quote_lock = asyncio.Lock()
        self.meme_lock = asyncio.Lock()
        self.meme_pool = deque(maxlen=120)
        self.meme_random = random.SystemRandom()
        self.meme_history_path = self.s.config.data_dir / 'meme_history.sqlite3'
        self.meme_history_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_history = ROOT / 'meme_history.sqlite3'
        if not self.meme_history_path.exists() and legacy_history.is_file():
            shutil.move(str(legacy_history), str(self.meme_history_path))
        self.video_catalog_path = ROOT / 'video_catalog.json'
        self.creator_sources_path = ROOT / 'creator_sources.json'
        self.source_failure_until = {}
        self.video_feed_cache = {}
        # No automatic generic stock/archival footage for cinematic edits or video briefs.
        self.strict_videos = True
        self.pexels_key = os.getenv('PEXELS_API_KEY', '').strip()
        self.pixabay_key = os.getenv('PIXABAY_API_KEY', '').strip()
        with managed_connection41(self.meme_history_path) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS meme_history (
                chat_id INTEGER NOT NULL, content_hash TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY(chat_id, content_hash))''')
            db.execute('''CREATE TABLE IF NOT EXISTS video_pages (
                source TEXT PRIMARY KEY, page INTEGER NOT NULL)''')

    async def quiz(self, chat_id, difficulty='random', kind='quiz'):
        """Curated cognitive questions, with persistent progressive difficulty.

        Trivia providers intentionally are not called: celebrity/dubbing/trivia
        questions and machine-translated nonsense were unacceptable.
        """
        from .quiz_cognitive import objective_question
        level = difficulty if kind != 'brain' else 'medium'
        async with self.quiz_lock:
            return await asyncio.to_thread(objective_question, self.s.config.data_dir,
                                           chat_id, level)

    @staticmethod
    def quotes(raw_html, author, url):
        soup = BeautifulSoup(raw_html, 'html.parser')
        body = soup.select_one('.mw-parser-output') or soup
        result = []
        for li in body.find_all('li'):
            if li.find_parent('li') or li.find_parent(class_=re.compile(r'navbox|toc|catlinks')):
                continue
            clone = BeautifulSoup(str(li), 'html.parser')
            nested = clone.find_all(['ul', 'ol'])
            reference = clean(nested[0].get_text(' ', strip=True))[:300] if nested else ''
            for node in nested:
                node.decompose()
            text = clean(clone.get_text(' ', strip=True))
            if not 35 <= len(text) <= 1800:
                continue
            if not (text.startswith(('"', '“', '«')) or li.find('i') or li.find('cite')):
                continue
            if re.search(r'ISBN|Categoria:|Editar|Wikimedia', text, re.I):
                continue
            result.append(TextPost(author, text.strip('"“”«» '), url,
                                   content_key(author + '|' + text), reference))
        return result

    async def philosophy(self, chat_id):
        async with self.quote_lock:
            seen = await self.s.publications.seen(chat_id, 'philosophy')
            for _ in range(4):
                while self.quote_pool:
                    item = self.quote_pool.popleft()
                    if item.key in seen:
                        continue
                    item.text = await self.s.translator.to_pt(item.text, 'auto')
                    if item.credit:
                        item.credit = clean(item.credit)
                    return item
                author = random.choice(self.sources['philosophers'])
                result = await self.web.json(self.sources['wikiquote_api'], params={
                    'action': 'parse', 'page': author, 'prop': 'text', 'format': 'json', 'redirects': 1})
                text = result.get('parse', {}).get('text', {})
                raw = text.get('*', '') if isinstance(text, dict) else text
                if not raw:
                    continue
                url = 'https://pt.wikiquote.org/wiki/' + quote(author.replace(' ', '_'), safe='')
                items = self.quotes(raw, author, url)
                random.shuffle(items)
                self.quote_pool.extend(items)
            raise SourceUnavailable('Não foi possível obter uma citação filosófica com fonte.')

    async def encyclopedia(self, chat_id, kind):
        seen = await self.s.publications.seen(chat_id, kind)
        result = await self.web.json(self.sources['wikipedia_api'], params={
            'action': 'query', 'format': 'json', 'formatversion': 2, 'generator': 'random',
            'grnnamespace': 0, 'grnlimit': 5, 'prop': 'extracts|info', 'exintro': 1,
            'explaintext': 1, 'exchars': 1100, 'inprop': 'url'})
        pages = result.get('query', {}).get('pages', [])
        if isinstance(pages, dict):
            pages = list(pages.values())
        random.shuffle(pages)
        for page in pages:
            text, title = clean(page.get('extract', '')), clean(page.get('title', ''))
            url = page.get('fullurl', '')
            key = content_key(title)
            if len(text) >= 150 and title and public_url(url) and key not in seen:
                return TextPost(title, await self.s.translator.to_pt(text, 'pt'),
                                url, key, 'Wikipédia | CC BY-SA')
        raise SourceUnavailable('Nenhum artigo novo adequado foi retornado pela Wikipédia.')

    def _used(self, chat_id, hashes):
        hashes = tuple(set(hashes))
        if not hashes:
            return False
        with managed_connection41(self.meme_history_path) as db:
            return db.execute(
                'SELECT 1 FROM meme_history WHERE chat_id=? AND content_hash IN ('
                + ','.join('?' for _ in hashes) + ') LIMIT 1',
                (chat_id, *hashes)
            ).fetchone() is not None

    def mark_video_published(self, chat_id, item):
        """Call only AFTER the Telegram message and publication commit succeed."""
        hashes = item.get('history_hashes', ())
        if not hashes:
            return
        with managed_connection41(self.meme_history_path) as db:
            db.executemany(
                'INSERT OR IGNORE INTO meme_history (chat_id,content_hash,created_at) VALUES (?,?,?)',
                [(chat_id, value, int(time.time())) for value in hashes]
            )

    def _next_page(self, source, maximum=20):
        with managed_connection41(self.meme_history_path) as db:
            row = db.execute('SELECT page FROM video_pages WHERE source=?', (source,)).fetchone()
            page = row[0] if row else 1
            db.execute('INSERT OR REPLACE INTO video_pages(source,page) VALUES(?,?)',
                       (source, 1 if page >= maximum else page + 1))
        return page

    @staticmethod
    def _public_video_platform(url):
        """Recognize public individual posts, never arbitrary pages or profiles."""
        if not isinstance(url, str) or not public_url(url):
            return None
        parsed = urlsplit(url)
        host, path = (parsed.hostname or '').casefold(), parsed.path
        if host in ('youtube.com', 'www.youtube.com', 'm.youtube.com'):
            if path in ('/watch', '/shorts') or path.startswith('/shorts/'):
                return 'youtube'
        if host == 'youtu.be' and re.fullmatch(r'/[A-Za-z0-9_-]{11}', path):
            return 'youtube'
        if host in ('tiktok.com', 'www.tiktok.com', 'm.tiktok.com', 'vm.tiktok.com', 'vt.tiktok.com'):
            if '/video/' in path or host.startswith(('vm.', 'vt.')):
                return 'tiktok'
        if host in ('instagram.com', 'www.instagram.com'):
            if re.match(r'^/(reel|p|tv)/[A-Za-z0-9_-]+/?$', path):
                return 'instagram'
        if host in ('vimeo.com', 'www.vimeo.com', 'player.vimeo.com'):
            if re.search(r'/\d+(?:/|$)', path):
                return 'vimeo'
        if host in ('dailymotion.com', 'www.dailymotion.com', 'dai.ly'):
            if '/video/' in path or host == 'dai.ly':
                return 'dailymotion'
        if host in ('reddit.com', 'www.reddit.com', 'old.reddit.com') and '/comments/' in path:
            return 'reddit'
        return None

    def _catalog(self, kind):
        """Operator-approved public posts from TikTok, Instagram, YouTube etc.

        Downloads depend on platform access and redistribution permission.
        No authentication bypass, private profiles or scraping of login-only pages.
        """
        items = []
        for path in (self.video_catalog_path, self.creator_sources_path):
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            entries = data.get('posts', []) if isinstance(data, dict) else data
            if not isinstance(entries, list):
                continue
            for entry in entries[:1000]:
                if not isinstance(entry, dict) or entry.get('approved') is not True:
                    continue
                if entry.get('kind', 'edits') != kind:
                    continue
                url = entry.get('url') or entry.get('mp4') or ''
                if not public_url(url):
                    continue
                platform = self._public_video_platform(url)
                title = str(entry.get('title') or '').strip()[:150]
                # Curator approval is mandatory even for direct MP4 links.
                if kind == 'edits' and (not title or not edit_quality(title)):
                    continue
                if kind == 'news' and (not title or not news_quality(title)):
                    continue
                source = 'catalog_platform' if platform else 'catalog'
                items.append({'url': url, 'post': str(entry.get('page') or url),
                              'title': title, 'quality': 100, 'source': source,
                              'platform': platform or 'direct', 'approved': True})
        self.meme_random.shuffle(items)
        return items[:75]

    async def _creator_feeds(self, kind):
        """Optional YouTube channel Atom feeds, configured by operator.

        YouTube provides these feeds without an API key. TikTok and Instagram
        have no equivalent dependable public RSS discovery; use approved posts.
        """
        if not self.creator_sources_path.is_file():
            return []
        try:
            config = json.loads(self.creator_sources_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return []
        feeds = config.get('youtube_channels', []) if isinstance(config, dict) else []
        if not isinstance(feeds, list):
            return []
        results = []
        for item in feeds[:12]:
            if not isinstance(item, dict) or item.get('enabled') is not True or item.get('kind', 'edits') != kind:
                continue
            channel = str(item.get('channel_id', ''))
            if not re.fullmatch(r'UC[A-Za-z0-9_-]{22}', channel):
                continue
            cache = self.video_feed_cache.get((channel, kind))
            if cache and cache[0] > time.monotonic():
                results.extend(cache[1]); continue
            try:
                xml, _, _ = await self.web.bytes('https://www.youtube.com/feeds/videos.xml?channel_id='+channel,
                                                 limit=700_000)
                root = ElementTree.fromstring(xml)
                found = []
                for element in root.iter():
                    if element.tag.rsplit('}', 1)[-1] != 'entry':
                        continue
                    values = {child.tag.rsplit('}', 1)[-1]: child.text for child in element}
                    video_id = values.get('videoId') or ''
                    title = values.get('title') or ''
                    score = edit_quality(title) if kind == 'edits' else news_quality(title)
                    if kind == 'news' and not score and len(title.strip()) >= 25:
                        # Operator-selected publisher channel: real timely headline,
                        # not forced to literally contain the word "news".
                        from .video_quality import REJECT
                        if not REJECT.search(normalized(title)):
                            score = 78
                    published = values.get('published') or ''
                    try:
                        when = datetime.fromisoformat(published.replace('Z', '+00:00'))
                        fresh = timedelta(0) <= datetime.now(timezone.utc)-when <= timedelta(days=14)
                    except (ValueError, TypeError):
                        fresh = False
                    if not fresh or not score or not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
                        continue
                    link = 'https://www.youtube.com/watch?v='+video_id
                    found.append({'url':link,'post':link,'title':title,'source':'youtube_feed',
                                  'quality':min(98,score+5),'platform':'youtube', 'trusted_channel':True})
                self.video_feed_cache[(channel, kind)] = (time.monotonic()+900, found)
                results.extend(found)
            except Exception as exc:
                await self.s.errors.record('creator_feed', RuntimeError(f'{channel}: {type(exc).__name__}'))
        return results[:60]

    async def _pexels(self, kind):
        """Optional professionally shot clips; not finished movie/TV fan edits."""
        if not self.pexels_key:
            return []
        try:
            import httpx
            q = self.meme_random.choice(self.STOCK_QUERIES if kind == 'edits' else
                                         ('cyber security', 'computer hacker', 'internet technology',
                                          'world news', 'celebrity red carpet'))
            page = await asyncio.to_thread(self._next_page, 'pexels:' + q, 15)
            result = await self.web.json('https://api.pexels.com/v1/videos/search',
                headers={'Authorization': self.pexels_key},
                params={'query': q, 'per_page': 20, 'page': page})
            found = []
            for video in result.get('videos', []):
                if not isinstance(video, dict) or not 5 <= video.get('duration', 9999) <= 90:
                    continue
                files = [f for f in video.get('video_files', []) if
                         f.get('file_type') == 'video/mp4' and
                         720 <= (f.get('width') or 0) <= 1920 and
                         (f.get('height') or 0) >= 720 and
                         public_url(f.get('link', ''))]
                if not files:
                    continue
                files.sort(key=lambda f: abs((f.get('width') or 1280) - 1280))
                f = files[0]
                found.append({'url': f['link'], 'post': video.get('url', f['link']),
                              'title': f'Pexels: {q}', 'source': 'pexels',
                              'quality': 60 + min(20, video['duration'])})
            self.meme_random.shuffle(found)
            return found[:18]
        except Exception as exc:
            await self.s.errors.record('video_pexels', exc)
            return []

    async def _pixabay(self, kind):
        """Optional second stock provider. Stock is not a finished cinematic edit."""
        if not self.pixabay_key:
            return []
        try:
            q = self.meme_random.choice(self.STOCK_QUERIES if kind == 'edits' else self.NEWS_TERMS)
            data = await self.web.json('https://pixabay.com/api/videos/', params={
                'key': self.pixabay_key, 'q': q, 'per_page': 20,
                'page': await asyncio.to_thread(self._next_page, 'pixabay:' + q, 12), 'safesearch': 'true'})
            found = []
            for item in data.get('hits', []):
                videos = item.get('videos') or {}
                for size in ('medium', 'small', 'large'):
                    entry = videos.get(size) or {}
                    link = entry.get('url','')
                    if public_url(link) and 100_000 <= int(entry.get('size') or 0) <= self.MAX_BYTES:
                        found.append({'url': link, 'post': item.get('pageURL',link),
                                      'title': 'Pixabay: '+q, 'source':'pixabay', 'quality':55})
                        break
            return found
        except Exception as exc:
            await self.s.errors.record('video_pixabay', RuntimeError(type(exc).__name__))
            return []

    async def _archive(self, kind):
        """Public-domain/CC0 MP4 from Internet Archive; mostly indie/public footage."""
        query = self.meme_random.choice(self.EDIT_QUERIES if kind == 'edits'
                                         else self.NEWS_TERMS)
        # Search video titles/subjects without relying on the broken meme API.
        words = [w for w in re.findall(r'[A-Za-z0-9]+', query) if len(w) > 2]
        if not words:
            return []
        needle = ' AND '.join('title:' + w for w in words[:3])
        search = f'mediatype:movies AND ({needle})'
        try:
            page = await asyncio.to_thread(self._next_page, 'archive:' + query, 8)
            result = await self.web.json('https://archive.org/advancedsearch.php', params={
                'q': search, 'rows': 15, 'page': page, 'output': 'json',
                'fl[]': ['identifier', 'title', 'publicdate', 'downloads']})
            docs = result.get('response', {}).get('docs', [])
            self.meme_random.shuffle(docs)
            found = []
            for doc in docs[:5]:
                identifier = str(doc.get('identifier', ''))
                if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,150}', identifier):
                    continue
                data = await self.web.json('https://archive.org/metadata/' + identifier)
                meta = data.get('metadata', {})
                rights = str(meta.get('licenseurl', '')) + ' ' + str(meta.get('rights', ''))
                if not re.search(r'creativecommons\.org/publicdomain/zero|creativecommons\.org/publicdomain/mark|\bCC0\b|\bpublic domain\b', rights, re.I):
                    continue
                clips = []
                for f in data.get('files', []):
                    name = str(f.get('name', ''))
                    try:
                        size = int(f.get('size', 0))
                        width = int(f.get('width', 0) or 0)
                    except (TypeError, ValueError):
                        continue
                    if (name.lower().endswith('.mp4') and
                        150_000 <= size <= self.MAX_BYTES and
                        (not width or width >= 720) and f.get('private') not in ('true', True)):
                        clips.append(f)
                if not clips:
                    continue
                clips.sort(key=lambda f: int(f.get('size', 0)), reverse=True)
                selected = clips[0]
                link = 'https://archive.org/download/' + quote(identifier, safe='') + '/' + quote(selected['name'], safe='/')
                found.append({'url': link,
                              'post': 'https://archive.org/details/' + quote(identifier),
                              'title': str(doc.get('title', identifier))[:150],
                              'source': 'archive', 'quality': 50})
            return found
        except Exception as exc:
            await self.s.errors.record('video_archive', exc)
            return []

    async def _news_rss(self):
        """Only real MP4 enclosures; an ordinary news article is NOT a video."""
        feeds = list(self.VIDEO_RSS)
        self.meme_random.shuffle(feeds)
        found = []
        for feed in feeds[:4]:
            try:
                raw, _, _ = await self.web.bytes(feed, limit=2 * 1024 * 1024)
                root = ElementTree.fromstring(raw)
                for element in root.iter():
                    if element.tag.rsplit('}', 1)[-1] not in ('item', 'entry'):
                        continue
                    title = next((x.text for x in element if x.tag.rsplit('}', 1)[-1] == 'title'), '') or ''
                    page = next((x.text for x in element if x.tag.rsplit('}', 1)[-1] == 'link'), '') or ''
                    pub = next((x.text for x in element if x.tag.rsplit('}', 1)[-1] in ('pubDate', 'published')), '') or ''
                    # Publisher video enclosure plus fresh article is stronger evidence
                    # than a generic keyword like 'world'. Do not fabricate a video.
                    if len(title.strip()) < 14:
                        continue
                    # A date is required to avoid presenting archival footage as breaking news.
                    if not pub:
                        continue
                    from email.utils import parsedate_to_datetime
                    try:
                        published = parsedate_to_datetime(pub)
                        if datetime.now(timezone.utc) - published.astimezone(timezone.utc) > timedelta(days=7):
                            continue
                    except (TypeError, ValueError, OverflowError):
                        continue
                    for media in element.iter():
                        if media.tag.rsplit('}', 1)[-1] not in ('enclosure', 'content'):
                            continue
                        link = media.get('url', '')
                        mime = media.get('type', '')
                        if mime.startswith('video/mp4') and public_url(link):
                            found.append({'url': link, 'post': page or link,
                                          'title': title[:150], 'source': 'rss',
                                          'quality': 84, 'trusted_feed': True})
            except Exception as exc:
                await self.s.errors.record('video_rss', exc)
        self.meme_random.shuffle(found)
        return found[:20]

    @staticmethod
    def _yt_search_sync(queries, kind='edits', headline=None):
        from .content_worker import content_operation
        return content_operation('search', queries=queries, kind=kind, headline=headline)

    @staticmethod
    def _yt_search_impl(queries, kind='edits', headline=None):
        """Bounded YouTube discovery with strict title-topic matching."""
        import yt_dlp
        results, search_errors = [], []
        opts = {'quiet': True, 'no_warnings': True, 'ignoreerrors': True,
                'extract_flat': 'in_playlist', 'skip_download': True,
                'socket_timeout': 12, 'retries': 1, 'playlistend': 8,
                'noplaylist': True, 'proxy': '', 'external_downloader': {'default': 'native'}}
        with yt_dlp.YoutubeDL(opts) as ydl:
            for query in queries[:4]:
                try:
                    info = ydl.extract_info('ytsearch8:' + query, download=False) or {}
                except Exception as exc:
                    search_errors.append(type(exc).__name__+': '+str(exc)[:100]); continue
                for entry in info.get('entries') or ():
                    if not isinstance(entry, dict):
                        continue
                    vid = str(entry.get('id') or '')
                    if not re.fullmatch(r'[A-Za-z0-9_-]{11}', vid):
                        continue
                    title = str(entry.get('title') or '')
                    score = edit_quality(title) if kind == 'edits' else news_quality(title,
                                                                                    uploaded=entry.get('upload_date'))
                    if not score:
                        continue
                    # A search hit must refer to the target subject, not an unrelated edit.
                    if kind == 'edits':
                        topic = next((t for t in EDIT_THEMES if t[2] == query), None)
                        if topic and not re.search(topic[1], normalized(title), re.I):
                            continue
                    elif headline and not news_matches_headline(title, headline):
                        continue
                    duration = entry.get('duration')
                    try:
                        if duration is not None and not 7 <= float(duration) <= 110:
                            continue
                    except (TypeError, ValueError):
                        continue
                    url = 'https://www.youtube.com/watch?v=' + vid
                    results.append({'url':url,'post':url,'title':title[:150],
                                    'source':'youtube','platform':'youtube','quality':score})
        if not results and search_errors:
            raise RuntimeError('YouTube discovery unavailable: '+'; '.join(search_errors[:2]))
        return results

    @staticmethod
    def _yt_download_sync(url, max_bytes, kind='edits', *, trusted=False):
        from .content_worker import content_operation
        return content_operation('download', url=url, max_bytes=max_bytes, kind=kind, trusted=trusted)

    @staticmethod
    def _yt_download_impl(url, max_bytes, kind='edits', *, trusted=False):
        """Download one public post and verify topic/date using full metadata."""
        import yt_dlp
        with tempfile.TemporaryDirectory(prefix='bot_edits_') as temp:
            target = Path(temp)
            options = {
                'quiet': True, 'no_warnings': True, 'noplaylist': True,
                'outtmpl': str(target / '%(id)s.%(ext)s'),
                'format': ('b[ext=mp4][height<=1080]/'
                           'bv*[ext=mp4][height<=1080]+ba[ext=m4a]/'
                           'b[height<=1080]/bv*+ba/b'),
                'merge_output_format': 'mp4',
                'socket_timeout': 18, 'retries': 2, 'fragment_retries': 2,
                'concurrent_fragment_downloads': 2, 'http_chunk_size': 2 * 1024 * 1024,
                'hls_prefer_native': True, 'proxy': '', 'external_downloader': {'default': 'native'},
                'postprocessor_args': {'ffmpeg_i': ['-protocol_whitelist', 'file,pipe', '-threads', '2']},
                'max_filesize': 75 * 1024 * 1024,
                'overwrites': True,
                'match_filter': (lambda item, *, incomplete=False:
                    'Duration outside 7-110s' if item.get('duration') is not None
                    and not 7 <= float(item['duration']) <= 110 else None),
            }
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=True)
            if not isinstance(info, dict):
                raise ValueError('Provider did not return video information')
            actual_title = str(info.get('title') or '')
            if not trusted:
                if kind == 'edits' and not edit_quality(actual_title):
                    raise ValueError('Downloaded content does not match an edit theme')
                if kind == 'news' and not news_quality(actual_title, uploaded=info.get('upload_date')):
                    raise ValueError('Downloaded video is not a timely news report')
            if kind == 'news' and info.get('upload_date') and not news_quality(
                    'technology news', uploaded=info.get('upload_date')):
                raise ValueError('News video is older than the allowed window')
            duration = info.get('duration')
            if duration is not None and not 7 <= float(duration) <= 110:
                raise ValueError('Video duration outside 7–110 seconds')
            if info.get('is_live') or info.get('live_status') in ('is_live', 'is_upcoming'):
                raise ValueError('Live streams are excluded')
            files = [f for f in target.iterdir()
                     if f.is_file() and f.suffix.lower() in ('.mp4', '.mkv', '.webm', '.mov')]
            if not files:
                raise ValueError('No video file was downloaded')
            source = max(files, key=lambda f: f.stat().st_size)
            if source.stat().st_size > 75 * 1024 * 1024:
                raise ValueError('Source is oversized')

            probe = {}
            if shutil.which('ffprobe'):
                p = subprocess.run([
                    'ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                    '-format_whitelist', 'mov,matroska,webm,ogg', '-show_entries',
                    'stream=codec_type,codec_name,width,height:format=duration',
                    '-of', 'json', str(source)
                ], capture_output=True, text=True, timeout=18)
                if p.returncode == 0:
                    probe = json.loads(p.stdout)
            streams = probe.get('streams', [])
            v = next((x for x in streams if x.get('codec_type') == 'video'), {})
            try:
                width, height = int(v.get('width') or 0), int(v.get('height') or 0)
            except (TypeError, ValueError):
                width, height = 0, 0
            if width and height and max(width, height) < 480:
                raise ValueError('Video is below the minimum resolution')
            actual_duration = probe.get('format', {}).get('duration')
            if actual_duration and not 7 <= float(actual_duration) <= 110:
                raise ValueError('Video duration outside the allowed range')

            # Prefer original file only if the video/audio codecs fit Telegram.
            audio = next((x for x in streams if x.get('codec_type') == 'audio'), {})
            compatible_codecs = (not v or v.get('codec_name') == 'h264') and (
                not audio or audio.get('codec_name') == 'aac')
            if (source.suffix.lower() == '.mp4'
                and source.stat().st_size <= max_bytes and compatible_codecs):
                raw = source.read_bytes()
                if len(raw) >= 100_000 and raw[4:8] == b'ftyp':
                    return raw

            if not shutil.which('ffmpeg'):
                raise RuntimeError('ffmpeg missing: pkg install ffmpeg')
            output = target / 'telegram.mp4'
            # Size cap is enforced after transcoding; avoid GIF, audio-only, AVI.
            cmd = [
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                '-nostdin', '-protocol_whitelist', 'file,pipe',
                '-format_whitelist', 'mov,matroska,webm,ogg', '-threads', '2', '-filter_threads', '1',
                '-i', str(source), '-map', '0:v:0', '-map', '0:a:0?',
                 '-vf', "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,fps=30,format=yuv420p",
                '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '27',
                '-maxrate', '1600k', '-bufsize', '3200k',
                '-c:a', 'aac', '-b:a', '96k', '-movflags', '+faststart',
                '-t', '110', str(output)
            ]
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=200)
            if p.returncode != 0 or not output.exists():
                raise RuntimeError('ffmpeg: ' + p.stderr[-400:])
            if output.stat().st_size > max_bytes:
                raise ValueError('Transcoded video exceeds 20 MB limit')
            raw = output.read_bytes()
            if len(raw) < 100_000 or raw[4:8] != b'ftyp':
                raise ValueError('Video conversion produced invalid MP4')
            return raw

    async def _youtube_candidates(self, kind):
        try:
            import yt_dlp  # noqa: F401
        except ImportError:
            if not getattr(self, '_yt_missing_reported', False):
                self._yt_missing_reported = True
                await self.s.errors.record('video_dependency', RuntimeError('Install yt-dlp: python -m pip install -U yt-dlp'))
            return []
        if kind == 'edits':
            queries = list(self.EDIT_QUERIES)
            self.meme_random.shuffle(queries)
            selected, headline = queries[:3], None
        else:
            # Prefer a current RSS headline and insist on two matching distinctive
            # words. Generic technology terms alone are not evidence of relevance.
            headline = None
            news = getattr(self.s, 'news', None)
            if news is not None:
                try:
                    articles = list(await asyncio.wait_for(news.refresh(), timeout=18))
                    self.meme_random.shuffle(articles)
                    headline = next((a.title for a in articles if len(headline_terms(a.title)) >= 3), None)
                except Exception:
                    headline = None
            if headline:
                selected = [headline + ' news short', headline + ' news report']
            else:
                selected = ['cybersecurity latest news report shorts',
                            'technology security news briefing shorts']
        try:
            return await asyncio.wait_for(asyncio.to_thread(
                self._yt_search_sync, selected, kind, headline), timeout=85)
        except Exception as exc:
            await self.s.errors.record('video_search', RuntimeError(type(exc).__name__+': '+str(exc)[:200]))
            return []

    async def _fetch_candidates(self, kind):
        curated = self._catalog(kind)
        cached = [x for x in self.meme_pool if x.get('category') == kind]
        # Do not erase cached candidates from the other publication category.
        self.meme_pool = deque((x for x in self.meme_pool if x.get('category') != kind), maxlen=120)
        candidates = curated + cached
        if len(candidates) < 12:
            # Channel feeds offer public, high-signal clips and require no search API.
            from_feeds, youtube = await asyncio.gather(self._creator_feeds(kind),
                                                       self._youtube_candidates(kind))
            candidates.extend(from_feeds)
            candidates.extend(youtube)
        if kind == 'news' and len(candidates) < 20:
            # Real MP4 enclosures in recent RSS articles, not arbitrary stock video.
            candidates.extend(await self._news_rss())
        unique = {}
        for item in candidates:
            if not isinstance(item, dict) or not isinstance(item.get('url'), str):
                continue
            url = item['url']
            if not public_url(url):
                continue
            title = item.get('title', '')
            if kind == 'edits' and not edit_quality(title):
                continue
            if kind == 'news' and not (news_quality(title) or item.get('trusted_channel') or item.get('trusted_feed')):
                continue
            # Reject candidate URL with known recent failure, avoid repeated provider hammering.
            if self.source_failure_until.get(url, 0) > time.monotonic():
                continue
            unique.setdefault(url, item)
        result = list(unique.values())
        # Retain quality priority, randomize only among comparable videos.
        self.meme_random.shuffle(result)
        result.sort(key=lambda x: x.get('quality', 0), reverse=True)
        return result[:60]

    async def videos(self, chat_id, category='edits'):
        from .workload import media_slot
        async with media_slot(self.s):
            return await self._videos(chat_id, category)

    async def _videos(self, chat_id, category='edits'):
        """Only subject-matched short MP4s. Never replace edits with stock footage."""
        if category not in ('edits', 'news'):
            raise ValueError('Invalid video category')
        async with self.meme_lock:
            seen = await self.s.publications.seen(chat_id, 'memes' if category == 'edits' else 'videonews')
            candidates = await self._fetch_candidates(category)
            failures = []
            for idx, item in enumerate(candidates[:24]):
                url = item['url']
                post = item.get('post', url)
                if post in seen:
                    continue
                hashes = [content_key('url:' + url), content_key('post:' + post)]
                if await asyncio.to_thread(self._used, chat_id, hashes):
                    continue
                try:
                    if item.get('source') in ('youtube','youtube_feed','catalog_platform'):
                        raw = await asyncio.wait_for(asyncio.to_thread(
                            self._yt_download_sync, url, self.MAX_BYTES, category,
                            trusted=bool(item.get('approved') or item.get('trusted_channel'))),
                            timeout=210)
                    else:
                        raw, _, _ = await self.web.bytes(url, limit=self.MAX_BYTES)
                    if len(raw) < 100_000 or raw[4:8] != b'ftyp':
                        raise ValueError('Invalid MP4 signature or insufficient video data')
                    hashes.append(hashlib.sha256(raw).hexdigest())
                    if await asyncio.to_thread(self._used, chat_id, hashes):
                        continue
                    self.meme_pool.extend({**other, 'category': category}
                                          for other in candidates[idx+1:idx+61])
                    return {'kind':'video','filename':'edit.mp4' if category=='edits' else 'video_news.mp4',
                            'raw':raw,'title':clean(item.get('title',''))[:120],
                            'url':post,'author':item.get('platform') or item.get('source',''),
                            'key':post,'history_hashes':hashes,'category':category}
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # A failed URL is not immediately retried on the next scheduled cycle.
                    self.source_failure_until[url] = time.monotonic()+min(3600, 300+len(failures)*120)
                    failures.append(f'{item.get("source", "unknown")}: {type(exc).__name__}: {str(exc)[:120]}')
            if failures:
                await self.s.errors.record('video_download', RuntimeError('; '.join(failures[:3])))
            raise SourceUnavailable(
                'No new relevant, valid short-form video was available from approved public sources. '
                'Unrelated stock footage was not substituted. Check /errors, creator_sources.json '
                'and video_catalog.json; some platforms may restrict access.')

    async def meme(self, chat_id):
        # BEHANC_CONSOLIDATED_1_MEME: humor no longer routes to cinematic edits.
        from .behanc_consolidated.shitpost import choose
        try:
            return await choose(self, chat_id)
        except ValueError as error:
            raise SourceUnavailable('Nenhum conteúdo adequado está disponível agora.') from error
