"""Async Sherlock-catalogue adapter: no pandas, subprocesses or downloaded code."""
from __future__ import annotations

import asyncio
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import quote, urlsplit

from .common import clean_url, stamp
from .transport import Unavailable

CATALOG = Path(__file__).parent / "data" / "sherlock_sites.json"


def username_variants(raw):
    raw = raw.strip().lstrip("@")
    if not raw or len(raw) > 64 or not re.fullmatch(r"[\w .-]+", raw, re.UNICODE):
        raise ValueError("Use a public username, for example /sherlock chacal812. No URLs, phone numbers or email addresses.")
    # Spaces do not denote an exact username. Only use explicit, labelled variants.
    if " " in raw:
        variants = [re.sub(r"\s+", "", raw), re.sub(r"\s+", "_", raw)]
    else:
        variants = [raw]
    return list(dict.fromkeys(variants))


def load_catalog(path=CATALOG):
    raw = json.loads(Path(path).read_text("utf-8"))
    raw = raw.get("sites", raw)
    if not isinstance(raw, dict):
        raise ValueError("Invalid Sherlock catalogue.")
    sites = {name: row for name, row in raw.items() if isinstance(row, dict) and "url" in row and "errorType" in row}
    if not sites:
        raise ValueError("Empty Sherlock catalogue.")
    return sites


def block_page(body):
    sample = body[:150_000].decode("utf-8", "replace").casefold()
    return any(token in sample for token in (
        "cf-chl-", "just a moment...", "verify you are human", "enable javascript and cookies to continue",
        'id="challenge-form"', "captcha-container", "access denied", "unusual traffic", "robot check"))


def classify(site, doc, target_url):
    if doc.status in {404, 410}:
        return "not_found", "profile_missing"
    try:
        codes = site.get("errorCode", [])
        codes = codes if isinstance(codes, list) else [codes]
        if doc.status in [int(c) for c in codes]:
            return "not_found", "catalogue_error_code"
    except (TypeError, ValueError):
        pass
    if not 200 <= doc.status < 300 or not doc.body:
        return "inconclusive", "unexpected_response"
    if block_page(doc.body):
        return "inconclusive", "protection_page"
    expected_host = urlsplit(target_url).hostname.removeprefix("www.")
    actual = urlsplit(doc.url)
    if actual.hostname.removeprefix("www.") != expected_host:
        return "inconclusive", "different_destination"
    if any(part in actual.path.casefold().split("/") for part in ("login", "signin", "sign-in", "auth", "challenge")):
        return "inconclusive", "login_required"
    kind = site["errorType"]
    if kind == "message":
        errors = site.get("errorMsg", [])
        errors = errors if isinstance(errors, list) else [errors]
        errors = [str(e).casefold() for e in errors if e]
        if not errors:
            return "inconclusive", "missing_catalogue_signature"
        content = doc.body.decode("utf-8", "replace").casefold()
        if any(error in content for error in errors):
            return "not_found", "catalogue_error_message"
    elif kind == "response_url":
        error_url = str(site.get("errorUrl", "")).rstrip("/")
        if not error_url:
            return "inconclusive", "missing_catalogue_signature"
        if doc.url.rstrip("/") == error_url:
            return "not_found", "catalogue_error_redirect"
    elif kind != "status_code":
        return "inconclusive", "unsupported_catalogue_rule"
    main = str(site.get("urlMain", "")).rstrip("/")
    if doc.url.rstrip("/") == main and target_url.rstrip("/") != main:
        return "inconclusive", "redirected_to_homepage"
    # A 200 response and matching Sherlock rule are candidates, not attribution.
    return "candidate", "catalogue_match_requires_review"


class Usernames:
    def __init__(self, http, store, settings, catalog_path=CATALOG):
        self.http, self.store, self.settings = http, store, settings
        self.catalog = load_catalog(catalog_path)
        self.catalog_hash = hashlib.sha256(Path(catalog_path).read_bytes()).hexdigest()
        self.lock = asyncio.Lock()

    async def check(self, name, site_name, site):
        url = str(site.get("url", "")).replace("{}", quote(name, safe=""))
        result = {"site": site_name, "username": name, "url": clean_url(url), "state": "inconclusive", "reason": "unchecked", "retrieved": stamp()}
        if site.get("isNSFW"):
            result.update(state="skipped", reason="excluded_catalogue_category")
            return result
        if site.get("request_method", "GET").upper() not in {"GET", "HEAD"}:
            result.update(state="skipped", reason="non_readonly_request")
            return result
        if not result["url"] or "{" in url or "}" in url:
            result.update(state="skipped", reason="unsupported_public_url")
            return result
        pattern = site.get("regexCheck")
        if pattern:
            try:
                if not re.search(pattern, name):
                    result.update(state="skipped", reason="username_format_for_site")
                    return result
            except re.error:
                result.update(state="skipped", reason="invalid_catalogue_rule")
                return result
        key = "username:" + hashlib.sha256((self.catalog_hash + site_name + ":" + name).encode()).hexdigest()
        cached = await self.store.cache_get(key)
        if cached:
            return {**cached, "cached": True}
        probe = str(site.get("urlProbe") or site["url"]).replace("{}", quote(name, safe=""))
        if not clean_url(probe) or "{" in probe or "}" in probe:
            result.update(state="skipped", reason="unsupported_probe")
            return result
        try:
            doc = await self.http.request(probe, limit=700_000)
            result["state"], result["reason"] = classify(site, doc, probe)
        except asyncio.CancelledError:
            raise
        except Unavailable as exc:
            result.update(reason=exc.reason)
        except Exception:
            result.update(reason="source_unavailable")
        await self.store.cache_put(key, result, 6 * 3600 if result["state"] in {"candidate", "not_found"} else 300)
        return result

    async def scan(self, raw, progress=None):
        variants = username_variants(raw)
        # Only one catalogue-wide scan may use this extension's HTTP pool at once.
        async with self.lock:
            queue = asyncio.Queue()
            for name in variants:
                for site_name, site in self.catalog.items():
                    queue.put_nowait((name, site_name, site))
            total, rows, started = queue.qsize(), [], time.time()
            last_progress = 0.0
            async def worker():
                nonlocal last_progress
                while True:
                    name, site_name, site = await queue.get()
                    try:
                        row = await self.check(name, site_name, site)
                        rows.append(row)
                        if progress and time.monotonic() - last_progress >= 15:
                            last_progress = time.monotonic()
                            await progress(len(rows), total)
                    finally:
                        queue.task_done()
            workers = [asyncio.create_task(worker()) for _ in range(self.settings.http_concurrency)]
            try:
                async with asyncio.timeout(self.settings.sherlock_timeout):
                    await queue.join()
            except TimeoutError:
                pass
            finally:
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
            done = {(r["username"], r["site"]) for r in rows}
            for name in variants:
                for site_name in self.catalog:
                    if (name, site_name) not in done:
                        rows.append({"site": site_name, "username": name, "url": "", "state": "inconclusive", "reason": "time_budget", "retrieved": stamp()})
            rows.sort(key=lambda r: (0 if r["state"] == "candidate" else 1, r["site"].casefold(), r["username"]))
            return {"query": raw, "variants": variants, "catalogue_sites": len(self.catalog),
                    "catalogue_sha256": self.catalog_hash, "created": stamp(started),
                    "elapsed": round(time.time() - started, 1), "rows": rows,
                    "counts": dict(Counter(r["state"] for r in rows))}
