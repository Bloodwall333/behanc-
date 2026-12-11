"""Independent, source-attributed RSS briefs and Wikimedia historical anniversaries.

No LLM-generated assertions, scraped full-text, fabricated events or required API keys.
"""
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import random
import time
from pathlib import Path
from .config import ROOT
from .news import parse_feed
from .online_content import TextPost
from .translation import clean
from .web import SourceUnavailable, public_url

TOPICS = ('headlines', 'cyber', 'science')


def read_brief_feeds(path=ROOT / 'brief_feeds.json'):
    raw = json.loads(Path(path).read_text(encoding='utf8'))
    if not isinstance(raw, dict) or any(not isinstance(raw.get(k), list) or not raw[k] or len(raw[k]) > 20 for k in TOPICS):
        raise ValueError('Expected nonempty lists for headlines, cyber and science')
    for topic, feeds in raw.items():
        for item in feeds:
            if (not isinstance(item, dict) or not isinstance(item.get('name'), str) or
                    not isinstance(item.get('url'), str) or not public_url(item['url'])):
                raise ValueError('Invalid brief source in '+topic)
    return raw


class Briefs:
    def __init__(self, service, web):
        self.s, self.web = service, web
        self.feeds = read_brief_feeds()
        self._cache = {}
        self._lock = asyncio.Lock()

    async def _articles(self, url, name, lang):
        # Group-independent 3 minute cache; refresh is serialized to avoid hammering feeds.
        async with self._lock:
            item = self._cache.get(url)
            if item and item[0] > time.monotonic():
                return list(item[1])
            raw, _, _ = await self.web.bytes(url, limit=1_500_000)
            result = parse_feed(raw, name, language=lang)
            self._cache[url] = (time.monotonic()+180, result)
            return list(result)

    async def brief(self, chat_id, topic):
        if topic not in TOPICS:
            raise ValueError('Invalid briefing topic')
        seen = await self.s.publications.seen(chat_id, topic)
        feeds = list(self.feeds[topic]); random.shuffle(feeds)
        errors = []
        for feed in feeds[:5]:
            try:
                articles = await self._articles(feed['url'], feed['name'], feed.get('language', 'auto'))
                # Prefer new high-signal items; still maintain publication-level dedupe.
                articles.sort(key=lambda a: (a.score(), a.published), reverse=True)
                for item in articles:
                    key = hashlib.sha256(item.link.encode('utf8')).hexdigest()[:32]
                    if key in seen: continue
                    summary = clean(item.summary or item.title)
                    if len(summary) < 35:
                        summary = item.title
                    return TextPost(item.title[:150], summary[:1300], item.link, key,
                                    item.source + ' | ' + datetime.fromtimestamp(item.published,timezone.utc).strftime('%d %b %Y %H:%M UTC'))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors.append((feed['name'], exc))
                await self.s.errors.record('brief_'+topic, exc, chat_id)
        raise SourceUnavailable('No recent, unused RSS item; check feed availability and /errors.')

    async def on_this_day(self, chat_id):
        now = datetime.now(timezone.utc)
        url = f'https://en.wikipedia.org/api/rest_v1/feed/onthisday/selected/{now.month:02d}/{now.day:02d}'
        payload = await self.web.json(url, limit=1_000_000)
        seen = await self.s.publications.seen(chat_id, 'history')
        events = list(payload.get('selected', []))
        random.shuffle(events)
        for event in events:
            if not isinstance(event, dict): continue
            year, snippet = str(event.get('year', '')), clean(event.get('text',''))
            pages = event.get('pages') or []
            links = [p.get('content_urls',{}).get('desktop',{}).get('page','') for p in pages if isinstance(p,dict)]
            link = next((u for u in links if isinstance(u,str) and public_url(u)), url)
            key = hashlib.sha256((str(now.month)+str(now.day)+year+snippet).encode()).hexdigest()[:32]
            if key not in seen and len(snippet) >= 35:
                return TextPost('On this day | '+year, snippet[:1300], link, key, 'Wikimedia | CC BY-SA')
        raise SourceUnavailable('No new sourced historical event today.')
