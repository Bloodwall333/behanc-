"""Public Telegraph pages with a first image and explicit source attribution."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urlsplit

from .common import clean_url, stamp
from .planner import search_url, render_map
from .transport import Unavailable


class PagePending(Unavailable):
    """createPage succeeded, but its getPage verification must be retried."""
    def __init__(self, url, reason, retry_at=0):
        self.url = url
        super().__init__(reason, retry_at)


def media_counts(nodes):
    """Media declared by the remote Telegraph document (not a playback guarantee)."""
    found = {"img": 0, "video": 0, "iframe": 0}
    def walk(part):
        if isinstance(part, dict):
            kind = part.get("tag")
            if kind in found and isinstance(part.get("attrs", {}).get("src"), str):
                found[kind] += 1
            for child in part.get("children", []):
                walk(child)
        elif isinstance(part, list):
            for child in part:
                walk(child)
    walk(nodes)
    return found


def node(tag, *children, **attrs):
    out = {"tag": tag}
    if children:
        out["children"] = list(children)
    if attrs:
        out["attrs"] = {str(k): str(v) for k, v in attrs.items()}
    return out


def link(label, url):
    return node("a", str(label), href=url)


def news_nodes(article, fallback_image="", *, include_video=True, include_image=True):
    """Readable content first; the first valid image also provides Telegraph cover metadata.

    Images and videos are separate nodes so an unsupported player cannot remove the
    article text. The still image is a *thumbnail* when video is also embedded.
    """
    nodes = []
    image = clean_url(article.get("media_image") or article.get("image") or fallback_image) if include_image else ""
    video = clean_url(article.get("video", "")) if include_video else ""
    kind = article.get("video_kind", "video")
    if video:
        if kind == "iframe":
            nodes.append(node("figure", node("iframe", src=video)))
        elif kind == "video":
            nodes.append(node("figure", node("video", src=video)))
    if image:
        # Publisher-provided still image also acts as fallback if a player
        # cannot render the video in a given Telegraph client.
        nodes.append(node("figure", node("img", src=image)))
    nodes += [node("h3", str(article.get("title") or "News report")),
              node("p", str(article.get("source") or "Public source"), " | ",
                   stamp(article["published"]) if article.get("published") else "Publication date not supplied"),
              node("p", link("Open indexed news listing" if article.get("source_link_kind") == "aggregator" else "Read the original article", article["url"]))]
    if article.get("full_text") and article.get("license"):
        nodes += [node("h4", "Article text under an open licence")]
        nodes += [node("p", para) for para in article["full_text"].split("\n\n") if para]
        nodes += [node("p", "Original publisher retains attribution. Licence: ",
                       link(article["license"], article["license"]))]
    else:
        nodes += [node("h4", "Reading summary"),
                  node("p", article.get("summary") or "No excerpt was provided by the source. Read the original linked article for the full text."),
                  node("p", "This is an attributed research summary. The complete article is available at its source, subject to the publisher's access rules.")]
    if video:
        nodes.append(node("p", "Video identified on the original article. Playback depends on the source and Telegraph client."))
    if article.get("media_image_kind") == "illustration":
        nodes.append(node("p", "Illustrative research cover; not a photo or video of the reported event."))
    nodes += [node("hr"), node("p", "Snapshot retrieved: " + article.get("retrieved", stamp())),
              node("p", "Published by MediaGuard Research. This result is a fixed snapshot.")]
    return nodes


def visible_text(nodes):
    """Extract only visible text to reject empty or non-text publications."""
    def walk(part):
        if isinstance(part, str):
            yield part
        elif isinstance(part, dict):
            for child in part.get("children", []):
                yield from walk(child)
        elif isinstance(part, list):
            for child in part:
                yield from walk(child)
    return " ".join(" ".join(walk(nodes)).split())


def has_readable_content(nodes):
    """At least 60 chars and a paragraph. Media cannot substitute for article text."""
    return (isinstance(nodes, list) and len(visible_text(nodes)) >= 60
            and any(isinstance(row, dict) and row.get("tag") == "p" for row in nodes))


def image_type(body):
    """Recognize safe raster formats using magic bytes, not a server MIME claim."""
    if body.startswith(b"\xff\xd8\xff"):
        return ("image/jpeg", "jpg")
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image/png", "png")
    if body.startswith((b"GIF87a", b"GIF89a")):
        return ("image/gif", "gif")
    return ("", "")


def case_nodes(case, image=""):
    data, nodes = case["payload"], []
    if clean_url(image):
        nodes.append(node("figure", node("img", src=image)))
    nodes += [node("h3", "Investigation route: " + case["title"]),
              node("p", f'Case {case["id"]} | {case["state"]} | revision {data["revision"]} | {stamp()}'),
              node("p", data["plan"]["method"]), node("h4", "Mind map / research branches")]
    # Native Telegraph branching remains readable if image uploads are denied.
    nodes.append(node("ul", *(node("li", node("strong", branch["name"]),
                      node("ul", *(node("li", step) for step in branch["steps"])))
                      for branch in data["plan"]["branches"])))
    nodes += [node("h4", "Analytical frameworks")]
    nodes.append(node("ul", *(node("li", node("strong", entry["name"]), ": ", entry["phase"],
                                    " | status: ", entry["status"])
                              for entry in data["plan"].get("frameworks", []))))
    nodes += [node("h4", "Evidence quality and untested hypotheses"),
              node("p", "The research plan is not proof. Claims require primary links, dates and at least one independent corroboration."),
              node("p", "Hypotheses: not yet tested. Relationship graph: only documented connections are accepted."),
              node("h4", "Prepared public search queries")]
    nodes.append(node("ul", *(node("li", link(query, search_url(query))) for query in data["plan"]["queries"])))
    nodes += [node("p", "Run these queries with /dork in Telegram. Search operators are interpreted by each index.")]
    nodes += [node("h4", "Tools and routes")]
    nodes.append(node("ul", *(node("li", link(tool["name"], tool["url"]), ": ", tool["use"]) for tool in data["plan"]["tools"])))
    nodes += [node("h4", "Saved public evidence")]
    if data["evidence"]:
        nodes.append(node("ul", *(node("li", link(item.get("title", "Source"), item["url"]), " | Retrieved: ", item.get("retrieved", "unrecorded")) for item in data["evidence"])))
    else:
        nodes.append(node("p", "No evidence recorded. The map is a plan, not an investigation finding."))
    nodes += [node("h4", "Timeline / source ledger")]
    if data["evidence"]:
        nodes.append(node("ul", *(node("li", "Date: ", item.get("published", "unknown"),
                          " | ", link(item.get("title", "Public source"), item["url"]),
                          " | Verification: ", "verified" if item.get("verified") else "unverified")
                          for item in data["evidence"])))
    else:
        nodes.append(node("p", "No dated events verified; the timeline is not populated."))
    nodes += [node("p", "Private notes are excluded. Public links and the objective appear on this unlisted public page. Export locally for the complete case record.")]
    return nodes


def username_nodes(report, image=""):
    nodes = [node("figure", node("img", src=image))] if clean_url(image) else []
    nodes += [node("h3", "Username research: " + report["query"]),
              node("p", "Exact variants checked: " + ", ".join(report["variants"])),
              node("p", f'{report["catalogue_sites"]} catalogue sites | {report["elapsed"]} seconds | {report["created"]}'),
              node("p", "; ".join(f'{key}: {value}' for key, value in report["counts"].items())),
              node("p", "Matches are public profile candidates. A matching username does not establish ownership, identity, guilt or a connection between accounts."),
              node("h4", "Candidates requiring manual verification")]
    found = [row for row in report["rows"] if row["state"] == "candidate"]
    if found:
        nodes.append(node("ul", *(node("li", link(row["site"] + " / " + row["username"], row["url"])) for row in found[:120])))
    else:
        nodes.append(node("p", "No candidates confirmed by the supported catalogue rules in this run."))
    nodes += [node("p", "Skipped and inconclusive sites are not negative findings. Download the complete JSON/CSV in Telegram for every site, reason, timestamp and candidate."),
              node("p", link("Source catalogue: Sherlock project", "https://github.com/sherlock-project/sherlock")),
              node("p", "Catalogue fingerprint (SHA-256): " + report["catalogue_sha256"])]
    return nodes


def domain_nodes(report, image=""):
    nodes = [node("figure", node("img", src=image))] if clean_url(image) else []
    nodes += [node("h3", "Passive domain report: " + report["query"]),
              node("p", "Retrieved: " + report["created"]),
              node("p", "Public DNS, registry metadata and certificate transparency. No port scanning, authentication or active probing."),
              node("h4", "DNS")]
    for kind, values in report["dns"].items():
        nodes += [node("p", kind + ": " + ("; ".join(values["answers"]) or "No record returned") + f' (DNS status {values["status"]})')]
    nodes += [node("h4", "RDAP public registration metadata")]
    if report["rdap"]:
        nodes += [node("pre", json.dumps(report["rdap"], ensure_ascii=False, indent=2))]
    else:
        nodes += [node("p", "Registration source unavailable for this run.")]
    nodes += [node("h4", "Certificate names (historical, not proof of current services)")]
    nodes += [node("p", ", ".join(report["certificates"]) or "No names returned.")]
    if report["unavailable"]:
        nodes += [node("p", "Incomplete sources: " + ", ".join(report["unavailable"]))]
    nodes += [node("h4", "Sources"), node("ul", *(node("li", link(url, url)) for url in dict.fromkeys(report["sources"])))]
    return nodes


class Publisher:
    def __init__(self, http, store, settings, folder):
        self.http, self.store, self.settings = http, store, settings
        self.folder = Path(folder)
        self.account_file = self.folder / "telegraph_account.json"
        self.lock = asyncio.Lock()
        self.next_at = 0.0
        self.token = ""
        self.cover = clean_url(os.getenv("RESEARCH_COVER_URL", "") or os.getenv("DORK_COVER_URL", ""))
        self.image_slots = asyncio.Semaphore(2)

    @staticmethod
    def _save(path, token):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, name = tempfile.mkstemp(prefix=".telegraph-", dir=str(path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"access_token": token}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    async def _api(self, method, data):
        delay = self.next_at - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            doc = await self.http.request("https://api.telegra.ph/" + method, method="POST", data=data, limit=180_000, redirects=0)
            payload = doc.json()
            if doc.status != 200 or not isinstance(payload, dict) or not payload.get("ok"):
                error = str(payload.get("error", "")) if isinstance(payload, dict) else ""
                match = re.search(r"FLOOD_WAIT_(\d+)", error)
                if match:
                    seconds = max(1, min(86400, int(match[1])))
                    await self.http._cooldown("api.telegra.ph", seconds, "publication_paused")
                    raise Unavailable("publication_paused", time.time() + seconds)
                message = error.upper()
                if any(reason in message for reason in ("CONTENT_FORMAT_INVALID", "CONTENT_TOO_BIG", "CONTENT_EMPTY", "INVALID_CONTENT")):
                    raise Unavailable("publication_content_rejected")
                if "FLOOD" in message or "TOO_MANY" in message or "RATE_LIMIT" in message:
                    raise Unavailable("publication_paused", time.time() + 120)
                if "ACCESS_TOKEN_INVALID" in message:
                    raise Unavailable("publication_account_unavailable")
                if "PAGE_ACCESS_DENIED" in message or "PAGE_NOT_FOUND" in message:
                    raise Unavailable("publication_cannot_edit")
                raise Unavailable("publication_unavailable", time.time() + 60)
            if not isinstance(payload.get("result"), dict):
                raise Unavailable("invalid_publication")
            return payload["result"]
        except (ValueError, UnicodeError):
            raise Unavailable("invalid_publication") from None
        finally:
            self.next_at = time.monotonic() + self.settings.telegraph_interval

    async def _token(self):
        if self.token:
            return self.token
        configured = os.getenv("RESEARCH_TELEGRAPH_TOKEN", "").strip()
        if configured:
            self.token = configured
        elif self.account_file.exists():
            try:
                self.token = json.loads(await asyncio.to_thread(self.account_file.read_text, "utf-8")).get("access_token", "")
            except (OSError, ValueError, AttributeError):
                raise Unavailable("publication_account_unavailable") from None
        else:
            result = await self._api("createAccount", {"short_name": "MediaGuardResearch", "author_name": "MediaGuard"})
            self.token = result.get("access_token", "")
            if self.token:
                await asyncio.to_thread(self._save, self.account_file, self.token)
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", self.token):
            self.token = ""
            raise Unavailable("publication_account_unavailable")
        return self.token

    async def upload_image(self, image_url):
        """Upload a verified small public image to Telegraph's own image host.

        Remote OG images are often hotlink-protected and invisible to Telegram's
        preview crawler. An image on telegra.ph/file is considerably more stable.
        """
        image_url = clean_url(image_url)
        if not image_url:
            return "", False
        if urlsplit(image_url).hostname == "telegra.ph" and urlsplit(image_url).path.startswith("/file/"):
            return image_url, True
        cache_key = "image:v630:" + hashlib.sha256(image_url.encode()).hexdigest()
        cached = await self.store.cache_get(cache_key)
        if isinstance(cached, str) and clean_url(cached):
            return cached, urlsplit(cached).hostname == "telegra.ph"
        async with self.image_slots:
            try:
                async with asyncio.timeout(9):
                    doc = await self.http.request(image_url, limit=4_000_000)
                    mime, extension = image_type(doc.body)
                    if doc.status != 200 or not mime or len(doc.body) > 4_000_000:
                        return "", False
                    remote = await self._upload_cover_bytes(doc.body, "research." + extension, mime)
                    if remote:
                        await self.store.cache_put(cache_key, remote, 7 * 86400)
                        return remote, True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Image transport failure must not break a readable news page.
                pass
        # Not a verified image. Do not insert a broken external URL.
        return "", False

    async def _upload_cover_bytes(self, raw, name, mime):
        """Upload a source thumbnail or explicitly illustrative fallback cover."""
        try:
            async with asyncio.timeout(8):
                result = await self.http.request("https://telegra.ph/upload", method="POST",
                    files={"file": (name, raw, mime)}, limit=90_000, redirects=0)
                payload = result.json()
                if result.status == 200 and isinstance(payload, list) and payload and isinstance(payload[0], dict):
                    src = str(payload[0].get("src", ""))
                    if src.startswith("/file/"):
                        candidate = clean_url("https://telegra.ph" + src)
                        if candidate and urlsplit_safe_host(candidate) == "telegra.ph":
                            return candidate
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        return ""

    @staticmethod
    def _draw_cover(title):
        """Make an honest visual placeholder, not a purported photo of an event."""
        import io
        import textwrap
        from PIL import Image, ImageDraw, ImageFont
        cover = Image.new("RGB", (960, 500), (16, 28, 45))
        draw = ImageDraw.Draw(cover)
        draw.rectangle((40, 48, 920, 54), fill=(82, 173, 235))
        try:
            bold = ImageFont.truetype("DejaVuSans-Bold.ttf", 42)
            small = ImageFont.truetype("DejaVuSans.ttf", 24)
        except OSError:
            bold = ImageFont.load_default()
            small = ImageFont.load_default()
        draw.text((52, 90), "MEDIAGUARD  /  RESEARCH", font=small, fill=(152, 202, 236))
        lines = textwrap.wrap(str(title or "News report"), width=34, break_long_words=True)[:4]
        for idx, line in enumerate(lines):
            draw.text((52, 156 + idx * 58), line, font=bold, fill=(245, 248, 253))
        draw.text((52, 450), "ILLUSTRATIVE COVER  |  ORIGINAL MEDIA UNAVAILABLE", font=small, fill=(169, 181, 200))
        out = io.BytesIO()
        cover.save(out, format="PNG", optimize=True)
        return out.getvalue()

    async def prepare_news_media(self, article):
        """Choose source image, or labelled generic cover; never invent news footage."""
        if article.get("media_prepared") and article.get("media_image"):
            return
        image = clean_url(article.get("image") or self.cover)
        article["media_image"] = ""
        article["media_image_kind"] = "none"
        if image:
            try:
                image_url, mirrored = await self.upload_image(image)
                if mirrored:
                    article["media_image"] = image_url
                    article["media_image_kind"] = "source" if article.get("image") else "configured_cover"
                    article["media_prepared"] = True
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        if os.getenv("RESEARCH_ILLUSTRATIVE_COVERS", "1") != "0":
            try:
                digest = hashlib.sha256(str(article.get("title", "")).encode()).hexdigest()
                cache_key = "illustration:v630:" + digest
                cached = await self.store.cache_get(cache_key)
                if cached and clean_url(cached):
                    article["media_image"] = cached
                    article["media_image_kind"] = "illustration"
                    article["media_prepared"] = True
                    return
                raw = await asyncio.to_thread(self._draw_cover, article.get("title", ""))
                uploaded = await self._upload_cover_bytes(raw, "research.png", "image/png")
                if uploaded:
                    article["media_image"] = uploaded
                    article["media_image_kind"] = "illustration"
                    article["media_prepared"] = True
                    await self.store.cache_put(cache_key, uploaded, 30 * 86400)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    async def verify_page(self, url, expected_nodes):
        """Read the durable remote document; do not confuse posting with verification.

        A present image/video node says it is embedded, NOT that a Telegram user
        can play it. A missing image node causes a rebuild rather than a false
        claim of image publication.
        """
        url = clean_url(url)
        parsed = urlsplit(url)
        if not url or parsed.hostname != "telegra.ph" or not re.fullmatch(r"/[A-Za-z0-9_/-]{1,240}", parsed.path):
            raise Unavailable("invalid_publication")
        fetched = await self._api("getPage", {"path": parsed.path.lstrip("/"), "return_content": "true"})
        result = fetched.get("content")
        if not has_readable_content(result):
            raise Unavailable("publication_blank_page")
        expected = visible_text(expected_nodes)
        actual = visible_text(result)
        if expected[:110] not in actual:
            raise Unavailable("publication_content_mismatch")
        have, need = media_counts(result), media_counts(expected_nodes)
        for tag in ("img", "video", "iframe"):
            if need[tag] and not have[tag]:
                raise Unavailable("publication_media_missing")
        return have

    async def publish(self, title, nodes, *, force=False):
        """Create one page and preserve the URL if verification temporarily fails."""
        if not has_readable_content(nodes):
            raise Unavailable("publication_empty_content")
        content = json.dumps(nodes, ensure_ascii=False, separators=(",", ":"))
        if len(content.encode()) > 60_000:
            raise Unavailable("publication_too_large")
        fingerprint = hashlib.sha256((title + content).encode()).hexdigest()
        cache_key = "page:v670:verified:" + fingerprint
        async with self.lock:
            if not force:
                cached = await self.store.cache_get(cache_key)
                if isinstance(cached, str) and clean_url(cached):
                    try:
                        await self.verify_page(cached, nodes)
                        return cached
                    except Unavailable:
                        pass
            token = await self._token()
            created = await self._api("createPage", {"access_token": token, "title": title[:240],
                    "author_name": "MediaGuard Research", "content": content, "return_content": "true"})
            url = clean_url(created.get("url"))
            path = created.get("path")
            if not url or urlsplit_safe_host(url) != "telegra.ph" or not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_/-]{1,240}", path):
                raise Unavailable("invalid_publication")
            try:
                returned = created.get("content")
                if not has_readable_content(returned):
                    raise Unavailable("publication_blank_page")
                await self.verify_page(url, nodes)
            except Unavailable as exc:
                raise PagePending(url, exc.reason, exc.retry_at) from exc
            await self.store.cache_put(cache_key, url, 365 * 86400)
            return url

    async def edit_page(self, url, title, nodes):
        """Repair an existing owned page without breaking already shared links."""
        if not has_readable_content(nodes):
            raise Unavailable("publication_empty_content")
        payload = json.dumps(nodes, ensure_ascii=False, separators=(",", ":"))
        if len(payload.encode()) > 60_000:
            raise Unavailable("publication_too_large")
        parsed = urlsplit(clean_url(url))
        if parsed.hostname != "telegra.ph" or not re.fullmatch(r"/[A-Za-z0-9_/-]{1,240}", parsed.path):
            raise Unavailable("invalid_publication")
        async with self.lock:
            token = await self._token()
            await self._api("editPage", {"access_token": token, "path": parsed.path.lstrip("/"),
                "title": title[:240], "author_name": "MediaGuard Research",
                "content": payload, "return_content": "true"})
            try:
                await self.verify_page(url, nodes)
            except Unavailable as exc:
                raise PagePending(url, exc.reason, exc.retry_at) from exc
        return url

    async def map_image(self, case):
        path = self.folder / "maps" / (case["id"] + f'-{case["payload"]["revision"]}.png')
        await asyncio.to_thread(render_map, case, path)
        try:
            raw = await asyncio.to_thread(path.read_bytes)
            digest = hashlib.sha256(raw).hexdigest()
            cached = await self.store.cache_get("map:" + digest)
            if cached:
                return cached
            doc = await self.http.request("https://telegra.ph/upload", method="POST",
                    files={"file": ("mindmap.png", raw, "image/png")}, limit=100_000, redirects=0)
            data = doc.json()
            if doc.status == 200 and isinstance(data, list) and data and isinstance(data[0], dict):
                src = data[0].get("src", "")
                url = clean_url("https://telegra.ph" + src) if str(src).startswith("/file/") else ""
                if url:
                    await self.store.cache_put("map:" + digest, url, 365 * 86400)
                    return url
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        return self.cover


def urlsplit_safe_host(url):
    from urllib.parse import urlsplit
    return urlsplit(url).hostname
