"""News snapshots and passive domain evidence. All endpoints are public HTTPS."""
from __future__ import annotations

import asyncio
from datetime import datetime
from email.utils import parsedate_to_datetime
import hashlib
import json
from pathlib import Path
import re
import time
import unicodedata
from urllib.parse import urlencode, urlsplit, urljoin, quote

from bs4 import BeautifulSoup
from defusedxml import ElementTree as ET

from .common import text, clean_url, domain_name, stamp
from .transport import Unavailable
from .relevance import interpret, score_article, search_phrase


def normalized(value):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKD", value.casefold()), re.UNICODE))


def topic_query(query):
    result = re.sub(r"^(?:[úu]ltimas?\s+not[ií]cias?\s+(?:sobre\s+|de\s+)?|latest\s+news\s+(?:about\s+|on\s+)?|news\s+about\s+)", "", query, flags=re.I)
    return result.strip() or query


def parse_feed(raw, provider):
    root = ET.fromstring(raw)
    rows = root.findall(".//item")
    atom = "{http://www.w3.org/2005/Atom}"
    if not rows:
        rows = root.findall(".//" + atom + "entry")
    out = []
    for row in rows[:60]:
        title = text(row.findtext("title") or row.findtext(atom + "title"), 220)
        url = row.findtext("link")
        if not url:
            link = row.find(atom + "link")
            url = link.attrib.get("href", "") if link is not None else ""
        url = clean_url(url)
        if not title or not url:
            continue
        summary = row.findtext("description") or row.findtext(atom + "summary") or ""
        source = text(row.findtext("source") or provider, 100)
        date = row.findtext("pubDate") or row.findtext(atom + "published") or row.findtext(atom + "updated") or ""
        try:
            published = parsedate_to_datetime(date).timestamp() if "," in date else datetime.fromisoformat(date.replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError, OverflowError):
            published = 0
        image = ""
        video = ""
        for tag in row.iter():
            if tag.tag.rsplit("}", 1)[-1] in {"content", "thumbnail", "enclosure"}:
                candidate = tag.attrib.get("url", "")
                mime = tag.attrib.get("type", "").lower()
                if mime.startswith("image/") or (not mime and re.search(r"\.(?:jpg|jpeg|png|webp)(?:$|\?)", candidate, re.I)):
                    image = clean_url(candidate) or image
                if mime.startswith("video/mp4") or re.search(r"\.mp4(?:$|\?)", candidate, re.I):
                    video = clean_url(candidate) or video
        if not image:
            img = BeautifulSoup(summary, "html.parser").find("img")
            image = clean_url(img.get("src")) if img else ""
        out.append({"title": title, "url": url, "source": source, "summary": text(summary, 1200),
                    "published": min(published, time.time() + 300), "image": image, "video": video,
                    "retrieved": stamp(), "page_url": "", "full_text": "", "license": ""})
    return out


def article_metadata(raw, url):
    soup = BeautifulSoup(raw, "html.parser")
    def meta(selector):
        node = soup.select_one(selector)
        return str(node.get("content", "")) if node else ""
    raw_image = meta('meta[property="og:image:secure_url"],meta[property="og:image"],meta[name="twitter:image"],meta[name="twitter:image:src"]')
    if not raw_image:
        # Publishers without OpenGraph metadata often publish a Schema.org image.
        for script in soup.select('script[type="application/ld+json"]')[:10]:
            try:
                model = json.loads((script.string or script.get_text() or '')[:60_000])
            except (TypeError, ValueError):
                continue
            pending = [model]
            for _ in range(35):
                if not pending or raw_image:
                    break
                node = pending.pop(0)
                if isinstance(node, list):
                    pending.extend(node[:12])
                elif isinstance(node, dict):
                    candidate = node.get('image') or node.get('thumbnailUrl')
                    if isinstance(candidate, str):
                        raw_image = candidate
                    elif isinstance(candidate, dict):
                        raw_image = candidate.get('url', '') or candidate.get('contentUrl', '')
                    for key in ('@graph', 'mainEntity', 'mainEntityOfPage', 'video', 'hasPart'):
                        if isinstance(node.get(key), (dict, list)):
                            pending.append(node[key])
    if not raw_image:
        # Same publisher, same page: a large editorial image, never logos/avatars.
        for img in soup.select('article img[src],main img[src],article img[data-src],main img[data-src]')[:20]:
            source = img.get('src') or img.get('data-src') or ''
            descriptor = ' '.join(str(img.get(k,'')) for k in ('alt','class','id')).lower()
            try:
                width, height = int(img.get('width', '0')), int(img.get('height', '0'))
            except (ValueError, TypeError):
                width, height = 0, 0
            if any(word in descriptor for word in ('avatar', 'logo', 'icon', 'author', 'profile', 'pixel')):
                continue
            if width and width < 240 or height and height < 150:
                continue
            if clean_url(urljoin(url, source)):
                raw_image = source
                break
    image = clean_url(urljoin(url, raw_image)) if raw_image else ""
    # Keep videos strictly tied to the publisher's article metadata. Never search
    # a different video based on keywords and misattribute it to this article.
    video = ""
    video_kind = ""
    for selector in ('meta[property="og:video:secure_url"]', 'meta[property="og:video"]',
                     'meta[name="twitter:player:stream"]', 'video[src]', 'video source[src]'):
        element = soup.select_one(selector)
        raw_video = (element.get('content') or element.get('src') or '') if element else ''
        candidate = clean_url(urljoin(url, str(raw_video))) if raw_video else ''
        if not candidate:
            continue
        mime = meta('meta[property="og:video:type"]') or (element.get('type') or '' if element else '')
        if 'video/mp4' in mime.lower() or re.search(r'\.mp4(?:$|[?#])', candidate, re.I):
            video, video_kind = candidate, "video"
            break
    if not video:
        # Many publishers expose video only in Schema.org VideoObject JSON-LD.
        # Scan a bounded amount of in-article markup, never crawl unrelated videos.
        for element in soup.select('script[type="application/ld+json"]')[:12]:
            try:
                model = json.loads((element.string or element.get_text() or '')[:60_000])
            except (ValueError, TypeError):
                continue
            queue = [model]
            for _ in range(30):
                if not queue:
                    break
                entry = queue.pop(0)
                if isinstance(entry, list):
                    queue.extend(entry[:10])
                elif isinstance(entry, dict):
                    kinds = entry.get('@type', [])
                    if isinstance(kinds, str):
                        kinds = [kinds]
                    if 'VideoObject' in kinds:
                        for key, kind in (('contentUrl', 'video'), ('embedUrl', 'iframe')):
                            url_value = entry.get(key, '')
                            if not isinstance(url_value, str):
                                continue
                            candidate = clean_url(urljoin(url, url_value))
                            host = urlsplit(candidate).hostname if candidate else ''
                            if candidate and (kind == 'video' and re.search(r'\.mp4(?:$|[?#])', candidate, re.I) or
                                              kind == 'iframe' and host in {'www.youtube.com', 'www.youtube-nocookie.com', 'player.vimeo.com'}):
                                video, video_kind = candidate, kind
                                break
                        if video:
                            break
                    for key in ('@graph', 'video', 'hasPart', 'mainEntity'):
                        if isinstance(entry.get(key), (dict, list)):
                            queue.append(entry[key])
            if video:
                break
    if not video:
        # Telegraph permits iframe nodes but the Telegram client controls playback.
        # Limit to known public embeds, not arbitrary tracking/player iframes.
        embeds = [meta('meta[name="twitter:player"]')]
        embeds.extend(str(i.get('src', '')) for i in soup.select('iframe[src]')[:8])
        for raw_embed in embeds:
            candidate = clean_url(urljoin(url, raw_embed)) if raw_embed else ''
            host = urlsplit(candidate).hostname if candidate else ''
            if host in {'www.youtube.com', 'www.youtube-nocookie.com', 'player.vimeo.com'} and (
                '/embed/' in urlsplit(candidate).path or '/video/' in urlsplit(candidate).path):
                video, video_kind = candidate, "iframe"
                break
    summary = text(meta('meta[property="og:description"],meta[name="description"]'), 1200)
    license_url = ""
    for link in soup.select('a[rel~="license"],link[rel~="license"]'):
        candidate = urljoin(url, str(link.get("href", "")))
        # Copying complete articles requires a redistribution licence.
        if re.match(r"^https?://creativecommons\.org/(?:licenses/(?:by|by-sa)/[1-4]\.0/|publicdomain/(?:zero|mark)/1\.0/)", candidate):
            license_url = candidate.replace("http://", "https://", 1)
            break
    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form", "noscript"]):
        tag.decompose()
    article = soup.select_one("article,main")
    paragraphs = [text(p.get_text(" ", strip=True), 4000) for p in article.select("p")[:90]] if article else []
    paragraphs = [p for p in paragraphs if len(p) > 50]
    full = "\n\n".join(paragraphs)[:24_000] if license_url else ""
    if not summary and paragraphs:
        summary = paragraphs[0][:1200]
    return {"image": image, "video": video, "video_kind": video_kind, "summary": summary, "license": license_url, "full_text": full}


class Sources:
    def __init__(self, http, store, settings, root: Path):
        self.http, self.store, self.settings, self.root = http, store, settings, root
        self.parse_slots = asyncio.Semaphore(2)

    async def news(self, query):
        query = topic_query(query)
        topic = interpret(query)
        cache_key = "news:v670:" + hashlib.sha256(query.casefold().encode()).hexdigest()
        cached = await self.store.cache_get(cache_key)
        if cached:
            return cached
        provider_query = search_phrase(topic)
        params = urlencode({"q": provider_query, "hl": "pt-BR", "gl": "BR", "ceid": "BR:pt-419"})
        endpoints = [("Google News", "https://news.google.com/rss/search?" + params, False),
                     ("Bing News", "https://www.bing.com/news/search?" + urlencode({"q": provider_query, "format": "rss"}), False)]
        try:
            feeds = json.loads((self.root / "feeds.json").read_text("utf-8"))
            for feed in feeds[:16]:
                if clean_url(feed.get("url")):
                    endpoints.append((feed.get("name", "RSS"), feed["url"], True))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        # Even search-engine RSS output is untrusted for relevance. Apply an
        # independent subject + event gate to EVERY provider, including generic RSS.
        failures = []
        async def read(name, url, filtered):
            try:
                doc = await self.http.request(url, limit=950_000)
                if doc.status != 200:
                    failures.append(name)
                    return []
                async with self.parse_slots:
                    found = await asyncio.to_thread(parse_feed, doc.body, name)
                relevant = []
                for row in found:
                    score, reason = score_article(topic, row)
                    if score > 0:
                        row["relevance_score"] = score
                        relevant.append(row)
                return relevant
            except asyncio.CancelledError:
                raise
            except Exception:
                failures.append(name)
                return []
        tasks = [asyncio.create_task(read(*endpoint)) for endpoint in endpoints]
        try:
            done, pending = await asyncio.wait(tasks, timeout=22)
            for task in pending:
                task.cancel()
            values = await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        # Google News RSS often points to an intermediate news.google.com page.
        # If an independent feed found the same headline on the publisher's
        # own HTTPS domain, prefer that canonical article *before* deduplication.
        # Otherwise do not invent an original URL from the source label.
        discovered = [row for group in values if isinstance(group, list) for row in group]
        def is_aggregator(url):
            return (urlsplit(url).hostname or "").lower() in {
                "news.google.com", "www.bing.com", "bing.com"}
        discovered.sort(key=lambda row: (not is_aggregator(row["url"]),
                                         row.get("relevance_score", 0), row["published"]), reverse=True)
        rows, urls, titles = [], set(), set()
        for row in discovered:
            title_key = normalized(row["title"].rsplit(" - ", 1)[0])
            if row["url"] in urls or title_key in titles:
                continue
            row["source_link_kind"] = "aggregator" if is_aggregator(row["url"]) else "publisher"
            rows.append(row)
            urls.add(row["url"])
            titles.add(title_key)
        rows.sort(key=lambda row: (row.get("relevance_score", 0), row["published"]), reverse=True)
        # Enrich only the strongest candidates, and reevaluate after metadata
        # extraction. This avoids spending requests on irrelevant generic feeds.
        rows = rows[:min(40, max(20, self.settings.news_limit * 2))]
        async def enrich(row):
            try:
                async with asyncio.timeout(9):
                    doc = await self.http.request(row["url"], limit=700_000)
                    ctype = doc.headers.get("content-type", "").lower()
                    if doc.status != 200 or "html" not in ctype:
                        return
                    if urlsplit(doc.url).hostname in {"news.google.com", "www.bing.com"}:
                        return  # Aggregator interstitials are not the publisher's article.
                    async with self.parse_slots:
                        info = await asyncio.to_thread(article_metadata, doc.body, doc.url)
                    for key, value in info.items():
                        if value:
                            row[key] = value
                    # Resolve a normal publisher redirect when available; no private decoder.
                    if urlsplit(doc.url).hostname not in {"news.google.com", "www.bing.com"}:
                        row["url"] = clean_url(doc.url) or row["url"]
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        enrich_tasks = [asyncio.create_task(enrich(row)) for row in rows]
        try:
            if enrich_tasks:
                await asyncio.gather(*enrich_tasks)
        finally:
            for task in enrich_tasks:
                if not task.done():
                    task.cancel()
            if enrich_tasks:
                await asyncio.gather(*enrich_tasks, return_exceptions=True)
        verified = []
        for row in rows:
            score, reason = score_article(topic, row)
            if score:
                row["relevance_score"] = score
                verified.append(row)
        verified.sort(key=lambda row: (row["relevance_score"], row["published"]), reverse=True)
        rows = verified[:self.settings.news_limit]
        result = {"query": query, "items": rows, "created": stamp(), "partial": bool(failures) or bool(pending),
                  "sources_failed": sorted(set(failures)), "relevance_version": "v590", "rejected_unrelated": True}
        if rows:
            await self.store.cache_put(cache_key, result, self.settings.cache_seconds)
        return result

    async def github(self, query):
        url = "https://api.github.com/search/repositories?" + urlencode({"q": query[:200], "per_page": 8, "sort": "updated"})
        payload = await self.http.json(url)
        return [{"title": text(row.get("full_name"), 150), "url": clean_url(row.get("html_url")),
                 "summary": text(row.get("description"), 450), "retrieved": stamp(), "source": "GitHub public repositories"}
                for row in payload.get("items", [])[:8] if isinstance(row, dict) and clean_url(row.get("html_url"))]

    async def domain(self, value):
        name = domain_name(value)
        cached = await self.store.cache_get("domain:" + name)
        if cached:
            return cached
        data = {"query": name, "created": stamp(), "dns": {}, "rdap": {}, "certificates": [], "sources": [], "unavailable": []}
        async def dns(kind):
            for base in ("https://dns.google/resolve?", "https://cloudflare-dns.com/dns-query?"):
                try:
                    payload = await self.http.json(base + urlencode({"name": name, "type": kind}), headers={"Accept": "application/dns-json"}, limit=120_000)
                    if not isinstance(payload, dict):
                        raise ValueError("Invalid DNS reply")
                    data["dns"][kind] = {"status": payload.get("Status"), "answers": [str(x.get("data", ""))[:500] for x in payload.get("Answer", [])[:12]]}
                    data["sources"].append(base.split("?")[0])
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue
            data["unavailable"].append("DNS " + kind)
        async def rdap():
            try:
                bootstrap = await self.store.cache_get("rdap-bootstrap")
                if bootstrap is None:
                    bootstrap = await self.http.json("https://data.iana.org/rdap/dns.json", limit=350_000)
                    await self.store.cache_put("rdap-bootstrap", bootstrap, 86400)
                tld = name.rsplit(".", 1)[-1]
                bases = [url for tlds, urls in bootstrap.get("services", []) if tld in tlds for url in urls if clean_url(url)]
                if not bases:
                    raise Unavailable("no_rdap_registry")
                url = bases[0].rstrip("/") + "/domain/" + quote(name, safe=".-")
                payload = await self.http.json(url, limit=600_000)
                # Do not republish registrant names, addresses, phone numbers or emails.
                data["rdap"] = {"domain": payload.get("ldhName", name), "status": payload.get("status", []),
                                "events": [{"action": e.get("eventAction"), "date": e.get("eventDate")} for e in payload.get("events", [])[:12]],
                                "nameservers": [n.get("ldhName", "") for n in payload.get("nameservers", [])[:15]]}
                data["sources"].append(url)
            except asyncio.CancelledError:
                raise
            except Exception:
                data["unavailable"].append("RDAP")
        async def ct():
            try:
                url = "https://crt.sh/?" + urlencode({"q": "%." + name, "output": "json"})
                payload = await self.http.json(url, limit=900_000)
                names = set()
                for row in payload[:1000]:
                    for candidate in str(row.get("name_value", "")).splitlines():
                        candidate = candidate.lower().removeprefix("*.")
                        if candidate == name or candidate.endswith("." + name):
                            names.add(candidate)
                data["certificates"] = sorted(names)[:50]
                data["sources"].append(url)
            except asyncio.CancelledError:
                raise
            except Exception:
                data["unavailable"].append("Certificate transparency")
        tasks = [asyncio.create_task(dns(k)) for k in ("A", "AAAA", "MX", "NS", "TXT")]
        tasks += [asyncio.create_task(rdap()), asyncio.create_task(ct())]
        try:
            _, pending = await asyncio.wait(tasks, timeout=30)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if pending:
                data["unavailable"].append("Time budget reached; some sources incomplete")
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.store.cache_put("domain:" + name, data, 3600)
        return data
