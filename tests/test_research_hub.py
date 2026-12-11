"""Offline behaviour, isolation, recovery and Telegram integration tests."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from email.utils import format_datetime
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

import httpx
from telegram.ext import Application, CommandHandler

from bot.research_hub.common import Settings, clean_url, domain_name
from bot.research_hub.store import Store
from bot.research_hub.transport import HTTP, Document, Unavailable, retry_seconds
from bot.research_hub.planner import make_plan, export_case
from bot.research_hub.sources import parse_feed, article_metadata, Sources, topic_query
from bot.research_hub.usernames import Usernames, classify, username_variants, load_catalog
from bot.research_hub.publishing import Publisher, case_nodes, news_nodes, username_nodes
from bot.research_hub.runtime import Hub, install, preview, session_export


class SyncTests(unittest.TestCase):
    def test_public_https_only(self):
        for url in ("http://example.org", "https://127.0.0.1", "https://user:password@example.org", "https://example.local", "https://[::1]"):
            self.assertFalse(clean_url(url))
        self.assertEqual(clean_url("https://example.org/a?utm_source=x&article=2#x"), "https://example.org/a?article=2")

    def test_domain_validation(self):
        self.assertEqual(domain_name("Example.ORG"), "example.org")
        self.assertEqual(domain_name("https://example.org/path"), "example.org")
        for value in ("127.0.0.1", "localhost", "example.local", "x; echo bad"):
            with self.assertRaises(ValueError):
                domain_name(value)

    def test_retry_after_date(self):
        later = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90))
        self.assertGreater(retry_seconds({"retry-after": later}), 85)
        self.assertEqual(retry_seconds({"retry-after": "1200"}), 1200)

    def test_username_variants_are_labelled(self):
        self.assertEqual(username_variants("Chacal 812"), ["Chacal812", "Chacal_812"])
        self.assertEqual(username_variants("@chacal812"), ["chacal812"])
        for raw in ("", "https://example.org", "x@example.org", "x;rm x"):
            with self.assertRaises(ValueError):
                username_variants(raw)

    def test_topic_query(self):
        self.assertEqual(topic_query("últimas notícias sobre Bitcoin"), "Bitcoin")
        self.assertEqual(topic_query("latest news about science"), "science")

    def test_catalogue_is_shipped(self):
        sites = load_catalog()
        self.assertGreater(len(sites), 400)
        self.assertIn("GitHub", sites)

    def test_preview_is_above(self):
        options = preview("https://telegra.ph/test")
        self.assertTrue(options.show_above_text)
        self.assertTrue(options.prefer_large_media)
        self.assertEqual(options.url, "https://telegra.ph/test")

    def test_rss_image_and_date(self):
        raw = b'''<rss xmlns:media="http://search.yahoo.com/mrss/"><channel><item>
          <title>Bitcoin update</title><link>https://example.org/a</link>
          <source>Publisher</source><pubDate>Thu, 15 Oct 2026 15:00:00 GMT</pubDate>
          <description>&lt;p&gt;Article summary&lt;/p&gt;</description><media:content url="https://example.org/a.jpg" type="image/jpeg"/>
          </item></channel></rss>'''
        row = parse_feed(raw, "RSS")[0]
        self.assertEqual(row["image"], "https://example.org/a.jpg")
        self.assertEqual(row["summary"], "Article summary")
        self.assertGreater(row["published"], 0)

    def test_xml_entities_rejected(self):
        from defusedxml.common import DefusedXmlException
        with self.assertRaises(DefusedXmlException):
            parse_feed(b'<!DOCTYPE x [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss>&xxe;</rss>', "X")

    def test_article_needs_republication_licence(self):
        raw = b'<html><meta property="og:image" content="/cover.jpg"><article><p>' + b'A public article paragraph. ' * 15 + b'</p></article></html>'
        data = article_metadata(raw, "https://example.org/a")
        self.assertFalse(data["full_text"])
        self.assertEqual(data["image"], "https://example.org/cover.jpg")
        self.assertTrue(data["summary"])
        licensed = raw.replace(b'<article>', b'<a rel="license" href="https://creativecommons.org/licenses/by/4.0/">CC</a><article>')
        self.assertTrue(article_metadata(licensed, "https://example.org/a")["full_text"])

    def test_news_image_is_first(self):
        article = {"title": "Test", "image": "https://example.org/a.jpg", "url": "https://example.org/a", "published": 0, "summary": "Summary"}
        nodes = news_nodes(article)
        self.assertEqual(nodes[0]["children"][0]["attrs"]["src"], article["image"])

    def test_plan_has_queries_and_tools_without_findings(self):
        plan = make_plan("Investigação de possível golpe example")
        self.assertEqual(plan["kind"], "fraud")
        self.assertEqual(len(plan["branches"]), 6)
        self.assertIn("site:github.com", " ".join(plan["queries"]))
        self.assertGreaterEqual(len(plan["tools"]), 4)

    def test_username_classification(self):
        site = {"errorType": "status_code", "urlMain": "https://example.org/"}
        def doc(code, body=b'<html>Profile</html>', url="https://example.org/test"):
            return Document(code, body, {}, url)
        self.assertEqual(classify(site, doc(404), "https://example.org/test")[0], "not_found")
        self.assertEqual(classify(site, doc(200), "https://example.org/test")[0], "candidate")
        self.assertEqual(classify(site, doc(200, b'Verify you are human'), "https://example.org/test")[0], "inconclusive")
        self.assertEqual(classify(site, doc(200, url="https://other.org/test"), "https://example.org/test")[0], "inconclusive")
        self.assertEqual(classify(site, doc(200, url="https://example.org/login"), "https://example.org/test")[0], "inconclusive")
        site = {"errorType": "message", "errorMsg": ["NO USER"]}
        self.assertEqual(classify(site, doc(200, b'no user'), "https://example.org/test")[0], "not_found")

    def test_settings_reject_excessive_concurrency(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "research_options.json").write_text('{"http_concurrency":200}')
            with self.assertRaises(ValueError):
                Settings.load(path)


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "research.sqlite3")
        await self.store.open()
        self.settings = Settings()
        self.clients = []

    async def asyncTearDown(self):
        for client in self.clients:
            await client.aclose()
        await self.store.close()
        self.temp.cleanup()

    def http(self, callback):
        client = httpx.AsyncClient(transport=httpx.MockTransport(callback))
        self.clients.append(client)
        return HTTP(self.store, self.settings, client)

    async def test_ownership_chat_and_restart(self):
        case = await self.store.new_case(1, -10, "Public case", make_plan("Public case"))
        self.assertIsNone(await self.store.case(case["id"], 2, -10))
        self.assertIsNone(await self.store.case(case["id"], 1, -11))
        with self.assertRaises(PermissionError):
            await self.store.change_case(case["id"], 2, -10, note="tamper")
        await self.store.change_case(case["id"], 1, -10, note="SECRET LOCAL NOTE")
        job = await self.store.new_job(1, -10, "news", {"query": "topic"})
        key = await self.store.save_session(1, -10, "news", {"query": "topic", "items": []})
        await self.store.close()
        await self.store.open()
        self.assertEqual((await self.store.job(job))["state"], "interrupted")
        self.assertIsNotNone(await self.store.session(key, 1, -10))
        case = await self.store.case(case["id"], 1, -10)
        self.assertNotIn("SECRET LOCAL NOTE", json.dumps(case_nodes(case)))
        self.assertIn("SECRET LOCAL NOTE", json.dumps(case["payload"]))

    async def test_evidence_dedup_and_state(self):
        case = await self.store.new_case(1, -1, "Case", make_plan("Case"))
        item = {"title": "Source", "url": "https://example.org/", "retrieved": "now"}
        case = await self.store.change_case(case["id"], 1, -1, evidence=[item, item], state="closed")
        self.assertEqual(len(case["payload"]["evidence"]), 1)
        self.assertEqual(case["state"], "closed")

    async def test_prompts_are_scoped_and_one_use(self):
        await self.store.prompt(1, -1, 100, "new")
        self.assertIsNone(await self.store.take_prompt(2, -1, 100))
        self.assertIsNone(await self.store.take_prompt(1, -2, 100))
        self.assertIsNotNone(await self.store.take_prompt(1, -1, 100))
        self.assertIsNone(await self.store.take_prompt(1, -1, 100))

    async def test_case_export_map_and_checksums(self):
        case = await self.store.new_case(1, -1, "Investigação pública example.org", make_plan("example.org"))
        path = await asyncio.to_thread(export_case, case, self.root / "export")
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(set(archive.namelist()), {"mindmap.png", "case.json", "report.md", "SHA256SUMS"})
            from PIL import Image
            image = Image.open(io.BytesIO(archive.read("mindmap.png")))
            self.assertEqual(image.size, (1440, 1500))
            import hashlib
            for line in archive.read("SHA256SUMS").decode().splitlines():
                digest, name = line.split("  ", 1)
                self.assertEqual(digest, hashlib.sha256(archive.read(name)).hexdigest())

    async def test_429_honours_cooldown_no_second_request(self):
        calls = []
        def handler(req):
            calls.append(req)
            return httpx.Response(429, headers={"Retry-After": "3600"})
        http = self.http(handler)
        for _ in range(2):
            with self.assertRaises(Unavailable) as ctx:
                await http.request("https://example.org/a")
            self.assertGreater(ctx.exception.retry_at, time.time() + 3500)
        self.assertEqual(len(calls), 1)
        http2 = self.http(handler)
        with self.assertRaises(Unavailable):
            await http2.request("https://example.org/b")
        self.assertEqual(len(calls), 1)

    async def test_403_not_retried_other_source_works(self):
        calls = []
        def handler(req):
            calls.append(req.url.host)
            return httpx.Response(403 if req.url.host == "blocked.org" else 200, content=b"OK")
        http = self.http(handler)
        with self.assertRaises(Unavailable):
            await http.request("https://blocked.org/a")
        self.assertEqual((await http.request("https://open.org/a")).status, 200)
        self.assertEqual(calls, ["blocked.org", "open.org"])

    async def test_404_is_not_retried_or_host_blocked(self):
        calls = []
        def handler(req):
            calls.append(req)
            return httpx.Response(404)
        http = self.http(handler)
        self.assertEqual((await http.request("https://example.org/a")).status, 404)
        self.assertEqual((await http.request("https://example.org/b")).status, 404)
        self.assertEqual(len(calls), 2)

    async def test_redirect_loop_and_private_hop(self):
        calls = []
        def handler(req):
            calls.append(str(req.url))
            return httpx.Response(302, headers={"location": "https://127.0.0.1/private"})
        http = self.http(handler)
        with self.assertRaises(Unavailable) as ctx:
            await http.request("https://example.org/a")
        self.assertEqual(ctx.exception.reason, "unsafe_address")
        self.assertEqual(len(calls), 1)
        loop = self.http(lambda req: httpx.Response(302, headers={"location": str(req.url)}))
        with self.assertRaises(Unavailable) as ctx:
            await loop.request("https://loop.org/a")
        self.assertEqual(ctx.exception.reason, "redirect_loop")

    async def test_response_size_bound(self):
        http = self.http(lambda req: httpx.Response(200, content=b"x" * 5000))
        with self.assertRaises(Unavailable) as ctx:
            await http.request("https://example.org/a", limit=200)
        self.assertEqual(ctx.exception.reason, "response_too_large")

    async def test_post_never_replayed_or_redirected(self):
        calls = []
        def handler(req):
            calls.append(req)
            return httpx.Response(302, headers={"location": "https://other.org/"})
        http = self.http(handler)
        with self.assertRaises(Unavailable):
            await http.request("https://api.telegra.ph/createPage", method="POST", data={"access_token": "secret"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].url.host, "api.telegra.ph")

    async def test_post_5xx_no_retry(self):
        calls = []
        def handler(req):
            calls.append(req)
            return httpx.Response(503)
        http = self.http(handler)
        with self.assertRaises(Unavailable):
            await http.request("https://api.telegra.ph/createPage", method="POST", data={"x": "y"})
        self.assertEqual(len(calls), 1)

    async def test_get_temporary_error_recovers(self):
        calls = []
        def handler(req):
            calls.append(req)
            return httpx.Response(503 if len(calls) == 1 else 200, content=b"OK")
        http = self.http(handler)
        self.assertEqual((await http.request("https://example.org/a")).body, b"OK")
        self.assertEqual(len(calls), 2)

    async def test_publisher_account_once_and_page_cached(self):
        calls = []
        def handler(req):
            calls.append(req.url.path)
            if req.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "a" * 60}})
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://telegra.ph/test-10-16"}})
        pub = Publisher(self.http(handler), self.store, replace(self.settings, telegraph_interval=0.01), self.root / "pub")
        page = [{"tag": "p", "children": ["Test"]}]
        first = await pub.publish("Test", page)
        self.assertEqual(first, await pub.publish("Test", page))
        self.assertEqual(calls, ["/createAccount", "/createPage"])
        self.assertEqual(pub.account_file.stat().st_mode & 0o777, 0o600)

    async def test_telegraph_flood_wait_persists(self):
        def handler(req):
            return httpx.Response(200, json={"ok": False, "error": "FLOOD_WAIT_200"})
        pub = Publisher(self.http(handler), self.store, self.settings, self.root / "pub")
        with self.assertRaises(Unavailable) as ctx:
            await pub._api("createAccount", {})
        self.assertEqual(ctx.exception.reason, "publication_paused")
        self.assertIsNotNone(await self.store.cache_get("host:api.telegra.ph"))

    async def test_catalogue_rules_and_readonly_only(self):
        http = NS(request=AsyncMock(return_value=Document(200, b"Profile", {}, "https://example.org/test")))
        engine = Usernames(http, self.store, self.settings)
        adult = await engine.check("test", "Excluded", {"url": "https://example.org/{}", "isNSFW": True})
        post = await engine.check("test", "POST", {"url": "https://example.org/{}", "request_method": "POST"})
        invalid = await engine.check("test", "Regex", {"url": "https://example.org/{}", "regexCheck": "^[0-9]+$"})
        self.assertEqual({adult["state"], post["state"], invalid["state"]}, {"skipped"})
        http.request.assert_not_called()

    async def test_sherlock_404_and_cache(self):
        http = NS(request=AsyncMock(return_value=Document(404, b"Missing", {}, "https://example.org/test")))
        engine = Usernames(http, self.store, self.settings)
        site = {"url": "https://example.org/{}", "errorType": "status_code"}
        first = await engine.check("test", "Example", site)
        second = await engine.check("test", "Example", site)
        self.assertEqual(first["state"], "not_found")
        self.assertTrue(second["cached"])
        self.assertEqual(http.request.await_count, 1)

    async def test_sherlock_deadline_is_inconclusive(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(1)
        engine = Usernames(NS(request=slow), self.store, replace(self.settings, sherlock_timeout=0.02))
        engine.catalog = {"Example": {"url": "https://example.org/{}", "errorType": "status_code"}}
        report = await engine.scan("test")
        self.assertEqual(report["counts"], {"inconclusive": 1})
        self.assertEqual(report["rows"][0]["reason"], "time_budget")

    async def test_navigation_never_calls_network_or_publisher(self):
        service = NS(config=NS(data_dir=self.root), bot=NS(edit_message_text=AsyncMock()), errors=NS(record=AsyncMock()))
        hub = Hub(service)
        hub.store = self.store
        hub.opened = True
        hub.http.request = AsyncMock(side_effect=AssertionError("No source access during navigation"))
        hub.publisher.publish = AsyncMock(side_effect=AssertionError("No publishing during navigation"))
        data = {"query": "Bitcoin", "mention": "User", "created": "now", "items": [
            {"title": "One", "source": "A", "url": "https://example.org/1", "page_url": "https://telegra.ph/one"},
            {"title": "Two", "source": "B", "url": "https://example.org/2", "page_url": "https://telegra.ph/two"}]}
        key = await self.store.save_session(1, -1, "news", data)
        query = NS(data=f"rh:page:{key}:1", answer=AsyncMock(), message=NS(message_id=50))
        update = NS(effective_user=NS(id=1), effective_chat=NS(id=-1), effective_message=NS(sender_chat=None), callback_query=query)
        await hub.callback(update, None)
        sent = service.bot.edit_message_text.call_args
        self.assertIn("Two", sent.args[0])
        self.assertEqual(sent.kwargs["link_preview_options"].url, "https://telegra.ph/two")
        hub.http.request.assert_not_called()
        hub.publisher.publish.assert_not_called()

    async def test_callback_rejects_different_owner(self):
        service = NS(config=NS(data_dir=self.root), bot=NS(edit_message_text=AsyncMock()), errors=NS(record=AsyncMock()))
        hub = Hub(service)
        hub.store, hub.opened = self.store, True
        key = await self.store.save_session(1, -1, "news", {"items": []})
        q = NS(data=f"rh:page:{key}:0", answer=AsyncMock(), message=NS(message_id=1))
        update = NS(effective_user=NS(id=2), effective_chat=NS(id=-1), effective_message=NS(sender_chat=None), callback_query=q)
        await hub.callback(update, None)
        service.bot.edit_message_text.assert_not_called()
        self.assertTrue(q.answer.call_args.kwargs["show_alert"])

    async def test_partial_publish_keeps_finished_pages(self):
        service = NS(config=NS(data_dir=self.root), bot=NS(edit_message_text=AsyncMock()), errors=NS(record=AsyncMock()))
        hub = Hub(service)
        hub.store = self.store
        data = {"query": "topic", "mention": "u", "created": "now", "items": [
            {"title": "First", "source": "A", "url": "https://example.org/1", "page_url": "https://telegra.ph/saved", "published": 0},
            {"title": "Second", "source": "B", "url": "https://example.org/2", "page_url": "", "published": 0}]}
        key = await self.store.save_session(1, -1, "news", data)
        session = await self.store.session(key, 1, -1)
        hub.publisher.publish = AsyncMock(side_effect=Unavailable("rate_limited"))
        await hub.publish_news(session, {"payload": {"mention": "u"}})
        saved = await self.store.session(key, 1, -1)
        self.assertEqual(saved["payload"]["items"][0]["page_url"], "https://telegra.ph/saved")
        self.assertEqual(hub.publisher.publish.await_count, 1)
        hub.publisher.publish = AsyncMock(return_value="https://telegra.ph/recovered")
        await hub.publish_news(saved, {"payload": {"mention": "u"}})
        self.assertEqual(hub.publisher.publish.await_count, 1)
        self.assertEqual(saved["payload"]["items"][1]["page_url"], "https://telegra.ph/recovered")

    async def test_twenty_pages_saved_before_final_news_card(self):
        service = NS(config=NS(data_dir=self.root), bot=NS(edit_message_text=AsyncMock()), errors=NS(record=AsyncMock()))
        hub = Hub(service)
        hub.store = self.store
        items = [{"title": f"News {i}", "source": "Publisher", "url": f"https://example.org/{i}",
                  "page_url": "", "published": 0, "summary": "Summary"} for i in range(20)]
        hub.sources.news = AsyncMock(return_value={"query": "Bitcoin", "created": "now", "items": items})
        counter = 0
        async def publish(*args):
            nonlocal counter
            counter += 1
            return f"https://telegra.ph/page-{counter}"
        hub.publisher.publish = AsyncMock(side_effect=publish)
        async def deliver(job, body, **kwargs):
            if "NEWS /" in body:
                rows = await self.store.recent(1, -1)
                self.assertEqual(sum(bool(r["page_url"]) for r in rows[0]["payload"]["items"]), 20)
                self.assertIn("20 results saved", body)
                self.assertTrue(kwargs["url"].startswith("https://telegra.ph/"))
        hub.deliver = AsyncMock(side_effect=deliver)
        await hub.run_job({"kind": "news", "owner": 1, "chat": -1,
                           "payload": {"query": "Bitcoin", "mention": "User", "message": 1}})
        self.assertEqual(counter, 20)

    async def test_source_failure_uses_other_news_provider(self):
        rss = b'<rss><channel><item><title>Bitcoin public news</title><link>https://publisher.org/a</link><description>Indexed summary</description></item></channel></rss>'
        def handler(req):
            if req.url.host == "news.google.com":
                return httpx.Response(429, headers={"Retry-After": "1200"})
            if req.url.host == "www.bing.com":
                return httpx.Response(200, content=rss)
            return httpx.Response(403)
        sources = Sources(self.http(handler), self.store, self.settings, self.root)
        report = await sources.news("últimas notícias sobre Bitcoin")
        self.assertEqual(len(report["items"]), 1)
        self.assertTrue(report["partial"])
        self.assertEqual(report["items"][0]["title"], "Bitcoin public news")
        self.assertIsNotNone(await self.store.cache_get("host:news.google.com"))

    async def test_old_revision_map_stays_marked_stale(self):
        case = await self.store.new_case(1, -1, "Case", make_plan("Case"))
        await self.store.change_case(case["id"], 1, -1, note="Later note")
        changed = await self.store.change_case(case["id"], 1, -1, map_url="https://telegra.ph/old", map_revision=1)
        self.assertTrue(changed["payload"]["map_stale"])

    async def test_corrupt_publication_account_preserves_file(self):
        folder = self.root / "pub"
        folder.mkdir()
        path = folder / "telegraph_account.json"
        path.write_text("{broken")
        pub = Publisher(self.http(lambda req: httpx.Response(500)), self.store, self.settings, folder)
        with self.assertRaises(Unavailable):
            await pub.publish("Page", [{"tag": "p", "children": ["Text"]}])
        self.assertEqual(path.read_text(), "{broken")

    async def test_job_failure_does_not_kill_worker(self):
        service = NS(config=NS(data_dir=self.root), bot=NS(edit_message_text=AsyncMock()), errors=NS(record=AsyncMock(return_value="REF")))
        hub = Hub(service)
        hub.store = self.store
        hub.deliver = AsyncMock()
        hub.run_job = AsyncMock(side_effect=[RuntimeError("One job failed"), None])
        keys = []
        for owner in (1, 2):
            key = await self.store.new_job(owner, -1, "news", {"message": 1})
            keys.append(key)
            hub.busy.add(owner)
            hub.queue.put_nowait(key)
        task = asyncio.create_task(hub.worker())
        try:
            await asyncio.wait_for(hub.queue.join(), 2)
            self.assertEqual((await self.store.job(keys[0]))["state"], "failed")
            self.assertEqual((await self.store.job(keys[1]))["state"], "done")
            self.assertFalse(hub.busy)
            self.assertFalse(task.done())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_installer_preserves_original_handlers(self):
        from bot import handlers as old_handlers, command_directory
        old_common, old_catalog = list(old_handlers.COMMON), command_directory.CATALOG
        app = Application.builder().token("123456:" + "x" * 35).build()
        async def old(*args):
            pass
        dork, screen = CommandHandler("dork", old), CommandHandler("screen", old)
        app.add_handler(dork)
        app.add_handler(screen)
        service = NS(config=NS(data_dir=self.root))
        try:
            install(app, service)
            self.assertIs(app.handlers[0][0], dork)
            self.assertIs(app.handlers[0][1], screen)
            commands = {n for group in app.handlers.values() for h in group if isinstance(h, CommandHandler) for n in h.commands}
            self.assertTrue({"osint", "sherlock", "s", "domain", "research", "dork", "screen"} <= commands)
            with self.assertRaises(RuntimeError):
                install(app, service)
        finally:
            old_handlers.COMMON[:] = old_common
            command_directory.CATALOG = old_catalog

    async def test_session_export_all_rows(self):
        report = {"rows": [{"site": "=danger", "username": "x", "state": "inconclusive", "reason": "timeout", "url": "", "retrieved": "now"}]}
        raw = session_export({"kind": "sherlock", "payload": {"report": report, "mention": "Telegram presentation"}})
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            self.assertNotIn("Telegram presentation", archive.read("results.json").decode())
            self.assertIn("'=danger", archive.read("sites.csv").decode("utf-8-sig"))


if __name__ == "__main__":
    unittest.main()
