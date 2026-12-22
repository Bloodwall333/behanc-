import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import json
import ipaddress
import logging
import re
import time
import unicodedata
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from defusedxml import ElementTree
from telegram import LinkPreviewOptions
from .config import ROOT
from .service import escaped
from .translation import clean
from .web import SourceUnavailable

def plain(value):
    return re.sub(r"\s+"," ",html.unescape(re.sub(r"<[^>]*>","",value or ""))).strip()

def normalized(title):
    text = unicodedata.normalize("NFKD",title.casefold())
    return " ".join(re.findall(r"[^\W_]+", text, flags=re.UNICODE))

def canonical(url):
    if len(url) > 1200: return ""
    p = urlsplit(url)
    if p.scheme != "https" or not p.netloc or p.username or p.password:
        return ""
    query = [(k,v) for k,v in parse_qsl(p.query) if not k.lower().startswith("utm_") and k.lower() not in ("fbclid","gclid")]
    return urlunsplit((p.scheme,p.netloc.lower(),p.path,urlencode(query),""))

@dataclass
class Article:
    title: str
    link: str
    source: str
    published: float
    summary: str = ""
    language: str = 'auto'
    video_urls: tuple = ()
    origin_key: str = ''
    @property
    def key(self):
        return self.origin_key or hashlib.sha256(normalized(self.title).encode()).hexdigest()[:32]
    def score(self, now=None):
        age = max(0,((now or time.time())-self.published)/3600)
        score = max(0,40-age*1.5)
        words = normalized(self.title+" "+self.summary[:200])
        urgency = ("breaking","urgente","terremoto","earthquake","tsunami","guerra","war","ceasefire","cessar fogo","ataque","attack","election","eleicao","pandemic","pandemia","crise","crisis")
        score += min(50, sum(12 for term in urgency if re.search(r"\b"+re.escape(term)+r"\b",words)))
        return round(min(100,score))

def parse_feed(raw, source, now=None, language='auto'):
    now = now or time.time()
    root = ElementTree.fromstring(raw)
    items = root.findall(".//item") or root.findall("{http://www.w3.org/2005/Atom}entry")
    if language == 'auto':
        language = root.findtext('.//channel/language', 'auto').split('-')[0]
    result = []
    for item in items[:100]:
        def value(*tags):
            for tag in tags:
                found = item.find(tag)
                if found is not None and found.text:
                    return found.text
            return ""
        title = plain(value("title","{http://www.w3.org/2005/Atom}title"))[:300]
        link = value("link")
        if not link:
            for child in item.findall("{http://www.w3.org/2005/Atom}link"):
                if child.get("rel","alternate") == "alternate":
                    link = child.get("href","")
                    break
        link = canonical(link)
        date = value("pubDate","{http://www.w3.org/2005/Atom}published","{http://www.w3.org/2005/Atom}updated","{http://purl.org/dc/elements/1.1/}date")
        try:
            try:
                parsed = parsedate_to_datetime(date)
            except (ValueError,TypeError):
                parsed = datetime.fromisoformat(date.replace("Z","+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            published = parsed.timestamp()
        except (ValueError,TypeError,OverflowError):
            continue  # Never label undated or stale items as current news.
        if title and link and now-24*3600 <= published <= now+600:
            summary = clean(value("description","{http://www.w3.org/2005/Atom}summary"))[:700]
            videos = []
            for child in item.iter():
                local = child.tag.split('}')[-1]
                if local in ('enclosure', 'content'):
                    url = canonical(child.get('url', child.get('href', '')))
                    mime = child.get('type', '')
                    if url and (mime.startswith('video/') or urlsplit(url).path.lower().endswith(('.mp4', '.webm', '.ogv'))):
                        videos.append(url)
            result.append(Article(clean(title),link,source,published,summary,language,tuple(videos)))
    return result

class News:
    def __init__(self, service):
        self.s = service
        self.session = None
        self.cache = {}
        self.lock = asyncio.Lock()
        self.last_fetch = 0
        self.articles = []
        self.sources = check_feeds(ROOT / "feeds.json")
        # MG_LATENCY_62728_RSS: do not repeatedly contact a known-failing feed.
        self._feed_retry_after = {}
        self._feed_failures = {}

    async def open(self):
        self.session = self.s.web

    async def close(self):
        pass  # The shared Web client is closed by the service lifecycle.

    async def fetch_one(self, source):
        url, name = source['url'], source['name']
        cached = self.cache.get(url, {})
        if time.monotonic() < self._feed_retry_after.get(url, 0):
            return cached.get('articles', [])
        headers = {}
        if cached.get('etag'): headers['If-None-Match'] = cached['etag']
        if cached.get('modified'): headers['If-Modified-Since'] = cached['modified']
        try:
            raw, response_headers, status = await self.session.bytes(url, headers=headers, limit=2*1024*1024)
            if status == 304:
                self._feed_retry_after.pop(url, None)
                self._feed_failures.pop(url, None)
                return cached.get('articles', [])
            articles = parse_feed(raw, name, language=source.get('language', 'auto'))
            self.cache[url] = {'etag':response_headers.get('etag'), 'modified':response_headers.get('last-modified'), 'articles':articles}
            self._feed_retry_after.pop(url, None)
            self._feed_failures.pop(url, None)
            return articles
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failures = min(8, self._feed_failures.get(url, 0) + 1)
            self._feed_failures[url] = failures
            # Security failures are never bypassed. Redirect errors cool down for 1h.
            pause = (3600 if 'redirected without a Location header' in str(exc)
                     else min(1800, 60 * 2 ** (failures - 1)))
            self._feed_retry_after[url] = time.monotonic() + pause
            # One miss is normal on a home line; the third in a row is worth one warning.
            if failures != 3:
                logging.getLogger('media_guard.news').info('feed skipped | %s | %s | try %d', name, type(exc).__name__, failures)
                return cached.get('articles', [])
            await self.s.errors.record('rss_fetch', RuntimeError(f'{name}: {type(exc).__name__}: {exc}'))
            return cached.get('articles', [])

    async def refresh(self):
        if time.time()-self.last_fetch<60:
            return self.articles
        results = await asyncio.gather(*(self.fetch_one(source) for source in self.sources))
        unique = {}
        now = time.time()
        for group in results:
            for article in group:
                if now-86400 <= article.published <= now+600:
                    unique.setdefault(article.key,article)
        self.articles = sorted(unique.values(),key=lambda x:(x.language == "pt", x.score(now),x.published),reverse=True)
        self.last_fetch = now
        return self.articles

    async def publish(self, chat_id, article):
        initial = await self.s.db.group(chat_id)
        if not initial or not initial['news_enabled'] or not initial['active']:
            return False
        original_key, priority = article.key, article.score() >= 65
        title = await self.s.translator.to_pt(article.title, article.language)
        summary = await self.s.translator.to_pt(article.summary, article.language) if article.summary else 'no summary from the source'
        translated = Article(title, article.link, article.source, article.published, summary, 'pt', article.video_urls, original_key)
        # Downloads happen outside the group lock so media deletion remains responsive.
        async with self.s.videos.prepare(translated) as clip:
            async with self.s.locks[chat_id]:
                cfg = await self.s.db.group(chat_id)
                if not cfg or not cfg['news_enabled'] or not cfg['active']: return False
                if original_key in await self.s.publications.seen(chat_id, 'news'): return False
                settings = await self.s.db.query("SELECT thread_id FROM content_settings WHERE chat_id=? AND kind='news'", (chat_id,), one=True)
                thread = settings['thread_id'] if settings else None
                label = 'news · highlight' if priority else 'news'
                stamp = datetime.fromtimestamp(article.published, timezone.utc).strftime('%d/%m/%Y, %H:%M UTC')
                if clip.illustrative:
                    video_label = 'illustrative video · may not show the event'
                elif getattr(clip, 'related', False):
                    video_label = 'related video from another outlet · may not show the event'
                else:
                    video_label = 'video from the news source'
                caption = f'<b>{escaped(title[:250])}</b>\n\n{video_label}'
                text = (f'<b>{label}</b>\n\n<b>{escaped(title[:300])}</b>\n\n'
                        f'{escaped(summary[:900])}\n\nsource · {escaped(article.source)}\n'
                        f'published · {stamp}\n\nfull story\n{escaped(article.link)}\n\n'
                        f'video · {escaped(clip.credit[:200])}\n<a href="{escaped(clip.source_url)}">video source</a>')
                ids = []
                try:
                    with clip.path.open('rb') as stream:
                        video = await self.s.bot.send_video(chat_id, stream, filename='noticia.mp4', caption=caption,
                            parse_mode='HTML', supports_streaming=True, message_thread_id=thread, write_timeout=90, read_timeout=60)
                    ids.append(video.message_id)
                    message = await self.s.bot.send_message(chat_id, text, parse_mode='HTML', message_thread_id=thread,
                        # Send independently: deletion timers may remove the video before
                        # Telegram resolves a reply reference (BadRequest 400).
                        link_preview_options=LinkPreviewOptions(is_disabled=False, url=article.link, prefer_large_media=True))
                    ids.append(message.message_id)
                    await self.s.publications.commit(chat_id, 'news', ids, original_key, pin_id=message.message_id, priority=priority)
                except BaseException:
                    await self.s.publications.rollback_sent(chat_id, ids)
                    raise
        return True

    async def pins(self):
        rows = await self.s.db.query("SELECT n.* FROM news_state n JOIN groups g ON g.chat_id=n.chat_id WHERE n.pin_wanted=1 AND n.pinned=0 AND g.news_enabled=1 AND g.active=1")
        for row in rows:
            try:
                await self.s.bot.pin_chat_message(row["chat_id"],row["message_id"],disable_notification=True)
                await self.s.db.execute("UPDATE news_state SET pinned=1 WHERE chat_id=? AND message_id=?",(row["chat_id"],row["message_id"]))
            except Exception as exc:
                await self.s.errors.record("news_pin",exc,row["chat_id"])

    async def cycle(self, only_chat=None):
        async with self.lock:
            groups = await self.s.db.query("SELECT chat_id FROM groups WHERE active=1 AND news_enabled=1")
            if only_chat is not None:
                groups = [g for g in groups if g["chat_id"]==only_chat]
            if not groups:
                return 0
            articles = await self.refresh()
            sent = 0
            for cfg in groups:
                chat_id = cfg["chat_id"]
                seen = {r["article_key"] for r in await self.s.db.query("SELECT article_key FROM news_seen WHERE chat_id=? AND seen_at>?",(chat_id,time.time()-7*86400))}
                article = next((a for a in articles if a.key not in seen),None)
                if article:
                    try:
                        sent += int(await self.publish(chat_id,article))
                    except Exception as exc:
                        await self.s.errors.record("news_delivery",exc,chat_id)
            await self.pins()
            return sent

    async def run(self):
        while True:
            started = time.monotonic()
            try:
                await self.cycle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.s.errors.record("news_worker",exc)
            await asyncio.sleep(max(1,self.s.config.news_interval-(time.monotonic()-started)))


def check_feeds(path):
    """Enforce HTTPS and a controlled, explicit list of publisher RSS feeds."""
    sources = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(sources, list) or not 1 <= len(sources) <= 20:
        raise ValueError("feeds.json requires 1-20 HTTPS publisher feeds.")
    for item in sources:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not 1 <= len(item["name"]) <= 80:
            raise ValueError("Every feed must have a valid publisher name.")
        if item.get('language', 'auto') not in ('auto', 'pt', 'en', 'es', 'fr', 'de', 'ar', 'it'):
            raise ValueError('Unsupported feed language. Use an ISO language code.')
        url = item.get("url", "")
        if not isinstance(url, str):
            raise ValueError("Every feed URL must be a string.")
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if (parsed.scheme != "https" or not host or parsed.username or parsed.password or parsed.fragment or
            host.lower() == "localhost" or host.lower().endswith((".local", ".internal")) or
            (address is not None and not address.is_global)):
            raise ValueError("RSS feeds must use public HTTPS addresses.")
    return sources
