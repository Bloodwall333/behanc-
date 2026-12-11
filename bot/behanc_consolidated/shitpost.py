"""Thematic discovery: TikTok/public curation, meme communities and Shorts."""
from __future__ import annotations
import asyncio
import hashlib
import html
import io
import json
import logging
from pathlib import Path
import random
import re
import tempfile
import time
import unicodedata
from urllib.parse import parse_qs, quote_plus, unquote, urlsplit, urlunsplit

from .delivery import Reservations
from .extract_worker import public_platform
from .processes import extractor

LOG = logging.getLogger('behanc.shitpost')
POSITIVE = re.compile(r'\b(?:shitpost\w*|memes?|humor|engracad\w*|comedia|funny|zoeira|zueira|resenha|risada|dank)\b')
NEGATIVE = re.compile(r'\b(?:tutorial|compilacao|compilation|full movie|filme completo|breaking news|noticias|curso|propaganda|giveaway|sorteio)\b')


def normalized(text):
    return ''.join(c for c in unicodedata.normalize('NFKD', str(text)).casefold()
                   if not unicodedata.combining(c))


def relevant(title, *, curated=False):
    text = normalized(title)
    return bool(text and not NEGATIVE.search(text) and (curated or POSITIVE.search(text)))


def canonical(url):
    if not public_platform(url):
        raise ValueError('Unsupported public post')
    p = urlsplit(url)
    host = p.hostname.lower().rstrip('.')
    query = ''
    if host.endswith('youtube.com') and p.path == '/watch':
        value = parse_qs(p.query).get('v', [''])[0]
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', value):
            raise ValueError('Invalid video identifier')
        query = 'v=' + value
    return urlunsplit(('https', host, p.path, query, ''))


class Engine:
    def __init__(self, content):
        self.content = content
        self.root = Path(content.video_catalog_path).parent
        self.db = str(content.meme_history_path)
        self.failures = {}
        self.cache = (0.0, [])
        self.queries = ('shitpost brasileiro memes shorts', 'humor brasileiro meme curto shorts',
                        'shitpost brasil tiktok meme')

    def curated(self):
        rows = []
        for name in ('shitpost_sources.json', 'creator_sources.json', 'video_catalog.json'):
            path = self.root / name
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 512000:
                continue
            try:
                data = json.loads(path.read_text('utf-8'))
            except (OSError, ValueError):
                continue
            entries = data.get('posts', []) if isinstance(data, dict) else data
            if not isinstance(entries, list):
                continue
            for entry in entries[:1000]:
                if not isinstance(entry, dict) or entry.get('approved') is not True:
                    continue
                if entry.get('kind') not in ('shitpost', 'memes', 'meme'):
                    continue
                url = entry.get('url', '')
                if public_platform(url) and relevant(entry.get('title', ''), curated=True):
                    rows.append({'url': canonical(url), 'title': entry['title'], 'curated': True})
        return rows

    async def tiktok_search(self):
        # A public web index discovers posts; yt-dlp handles the actual extraction.
        # Failure/403 yields no candidates and a finite provider cooldown.
        if self.failures.get('tiktok_index', 0) > time.monotonic():
            return []
        query = 'site:tiktok.com/ "shitpost" "brasil"'
        try:
            raw, _, _ = await asyncio.wait_for(self.content.web.bytes(
                'https://www.bing.com/search?q=' + quote_plus(query), limit=500000), 8)
            text = html.unescape(raw.decode('utf-8', 'replace'))
            urls = re.findall(r'https://(?:www\.)?tiktok\.com/@[A-Za-z0-9_.-]+/video/\d+', text)
            return [{'url': url, 'title': 'shitpost', 'curated': False}
                    for url in dict.fromkeys(urls)][:8]
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.failures['tiktok_index'] = time.monotonic() + 600
            LOG.info('TikTok discovery unavailable: %s', type(error).__name__)
            return []

    async def communities(self):
        rows = []
        sources = getattr(self.content, 'sources', {}).get('meme_subreddits', [])
        for name in sources[:2]:
            if not re.fullmatch(r'[A-Za-z0-9_]{1,40}', str(name)):
                continue
            key = 'reddit:' + name
            if self.failures.get(key, 0) > time.monotonic():
                continue
            try:
                result = await asyncio.wait_for(self.content.web.json(
                    'https://www.reddit.com/r/' + name + '/hot.json?limit=12'), 5)
                for child in result.get('data', {}).get('children', [])[:12]:
                    data = child.get('data', {})
                    if data.get('over_18') or not relevant(data.get('title', ''), curated=True):
                        continue
                    post = 'https://www.reddit.com' + str(data.get('permalink', ''))
                    url = data.get('url_overridden_by_dest') or data.get('url') or ''
                    is_image = (urlsplit(url).hostname or '').endswith('redd.it') and urlsplit(url).path.lower().endswith(('.jpg', '.jpeg', '.png', '.gif'))
                    if is_image and public_platform(url):
                        rows.append({'url': canonical(url), 'post': post, 'title': data['title'],
                                     'curated': True, 'image': True})
                    elif data.get('is_video') and public_platform(post):
                        rows.append({'url': canonical(post), 'title': data['title'], 'curated': True})
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.failures[key] = time.monotonic() + 600
                LOG.info('Meme community unavailable: %s', type(error).__name__)
        return rows

    async def discover(self):
        if len(self.failures) > 128:
            now = time.monotonic()
            self.failures = {k: v for k, v in self.failures.items() if v > now}
        curated = await asyncio.to_thread(self.curated)
        if self.cache[0] > time.monotonic():
            rows = curated + list(self.cache[1])
        else:
            async def shorts():
                if self.failures.get('youtube', 0) > time.monotonic():
                    return []
                try:
                    rows = await extractor({'op': 'search', 'query': random.choice(self.queries)}, timeout=22)
                    return [x for x in rows if relevant(x.get('title', '')) and (
                        x.get('duration') is None or 7 <= float(x['duration']) <= 110)]
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self.failures['youtube'] = time.monotonic() + 180
                    LOG.info('Shorts discovery unavailable: %s', type(error).__name__)
                    return []
            found = await asyncio.gather(self.tiktok_search(), shorts(), self.communities(), return_exceptions=True)
            fetched = [x for group in found if isinstance(group, list) for x in group]
            self.cache = (time.monotonic() + 600, fetched[:40])
            rows = curated + fetched
        unique = {}
        for row in rows:
            url = row.get('url', '')
            if public_platform(url) and self.failures.get(url, 0) <= time.monotonic():
                unique.setdefault(canonical(url), row)
        result = list(unique.values())
        random.SystemRandom().shuffle(result)
        result.sort(key=lambda x: (not x.get('curated', False), 'tiktok.com' not in x['url']))
        return result[:24]

    async def image(self, item, limit):
        raw, _, _ = await self.content.web.bytes(item['url'], limit=min(limit, 8 * 1024**2))
        from PIL import Image
        def verify():
            with Image.open(io.BytesIO(raw)) as image:
                if image.format not in ('JPEG', 'PNG', 'GIF') or image.width * image.height > 16_000_000:
                    raise ValueError('Image format or size rejected')
                form = image.format
                image.verify()
            return ('animation', 'meme.gif') if form == 'GIF' else ('photo', 'meme.' + ('png' if form == 'PNG' else 'jpg'))
        kind, filename = await asyncio.to_thread(verify)
        return raw, kind, filename, item['title']

    async def take(self, chat):
        maximum = min(int(getattr(self.content, 'MAX_BYTES', 32 * 1024**2)), 32 * 1024**2)
        candidates = await self.discover()
        for item in candidates[:4]:
            url = canonical(item['url'])
            hashes = [hashlib.sha256(('url:' + url).encode()).hexdigest()[:32],
                      hashlib.sha256(('post:' + item.get('post', url)).encode()).hexdigest()[:32]]
            if await asyncio.to_thread(self.content._used, chat, hashes):
                continue
            try:
                from ..workload import media_slot
                # Discovery does not occupy the heavy-work slot. Release it
                # between candidates so queued foreground work can proceed.
                async with media_slot(self.content.s):
                    if item.get('image'):
                        raw, kind, filename, title = await self.image(item, maximum)
                    else:
                        with tempfile.TemporaryDirectory(prefix='link_delivery_', dir=self.content.s.config.data_dir) as folder:
                            metadata = await extractor({'op': 'download', 'url': url, 'directory': folder,
                                                        'max_bytes': maximum}, timeout=55)
                            title = metadata['title']
                            if not relevant(title, curated=bool(item.get('curated'))):
                                raise ValueError('Extracted video is unrelated to the meme request')
                            file = Path(metadata['path']).resolve(strict=True)
                            if not file.is_relative_to(Path(folder).resolve()) or file.is_symlink() or file.stat().st_size > maximum:
                                raise ValueError('Extractor file escaped its operation')
                            raw = await asyncio.to_thread(file.read_bytes)
                        kind, filename = 'video', 'shitpost.mp4'
                media_hash = hashlib.sha256(raw).hexdigest()
                hashes.append(media_hash)
                if await asyncio.to_thread(self.content._used, chat, hashes):
                    continue
                store = Reservations(self.db)
                if not await asyncio.to_thread(store.action, 'reserve', chat, media_hash):
                    continue
                return {'kind': kind, 'filename': filename, 'raw': raw, 'title': title[:150],
                        'url': item.get('post', url), 'key': item.get('post', url),
                        'history_hashes': hashes, 'category': 'shitpost',
                        '_behanc_reservation': {'db': self.db, 'key': media_hash}}
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.failures[url] = time.monotonic() + 600
                LOG.info('Meme candidate rejected: %s', type(error).__name__)
        raise ValueError('Nenhum conteúdo adequado está disponível agora.')


async def choose(content, chat):
    engine = getattr(content, '_behanc_shitpost', None)
    if engine is None:
        engine = Engine(content)
        content._behanc_shitpost = engine
    async with content.meme_lock:
        voice = getattr(content.s, 'voice', None)
        driver = getattr(voice, 'driver', None)
        capacity = (getattr(driver, 'telemetry', None) or {}).get('cpu_percent_capacity')
        playing = bool(getattr(getattr(content.s, 'screen', None), 'busy', False)) or getattr(getattr(content.s, 'music', None), 'current', None) is not None
        if playing and type(capacity) in (int, float) and capacity >= 85:
            raise ValueError('A reprodução atual precisa de prioridade. Tente novamente em instantes.')
        try:
            async with asyncio.timeout(105):
                return await engine.take(chat)
        except asyncio.TimeoutError:
            raise ValueError('As fontes não responderam a tempo.') from None
