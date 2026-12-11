"""Additive Telegram handlers, bounded jobs and persistent research navigation."""
from __future__ import annotations

import asyncio
from collections import Counter
import copy
import csv
from datetime import datetime
import functools
import io
import json
import logging
from pathlib import Path
import re
import time
import zipfile
from zoneinfo import ZoneInfo

from telegram import (InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup,
                      ForceReply, LinkPreviewOptions, InputMediaPhoto, InputMediaVideo)
from telegram.error import BadRequest, TelegramError
from telegram.ext import (CommandHandler, CallbackQueryHandler, MessageHandler,
                          ApplicationHandlerStop, filters)

from ..config import ROOT
from ..handlers import safe_reply
from . import VERSION
from .common import Settings, esc, mention, clean_url, text, stamp, domain_name
from .store import Store
from .transport import HTTP, Unavailable
from .planner import make_plan, export_case, search_url, TOOLS, render_dashboard, synthesise_case
from .sources import Sources
from .usernames import Usernames, username_variants
from .publishing import Publisher, PagePending, image_type, case_nodes, news_nodes, username_nodes, domain_nodes

LOG = logging.getLogger("media_guard.research_hub")

HELP = ("<b>PUBLIC RESEARCH</b>\n\n"
        "<code>/sherlock chacal812</code> Check public username candidates.\n"
        "<code>/domain example.org</code> Passive DNS, RDAP and certificate report.\n"
        "<code>/research history</code> Reopen recent saved results.\n"
        "<code>/research sources</code> DorkSearch PRO and Boitatá OSINT.\n"
        "<code>/research dork PUBLIC TOPIC</code> Build scoped public-index queries.\n"
        "<code>/research jobs</code> View queued, completed or interrupted jobs.\n"
        "<code>/research cancel JOB_ID</code> Cancel your job.\n\n"
        "<b>Case actions</b>\n"
        "<code>/synth CASE_ID</code> Evidence synthesis and missing corroboration.\n\n"
        "Maps and reports are unlisted public Telegraph pages. Use public evidence; "
        "notes are excluded from Telegraph. Results and buttons are scoped to their "
        "requester and chat. /dork keeps its existing behaviour.")


def preview(url):
    return LinkPreviewOptions(is_disabled=not bool(url), url=url or None,
                              prefer_large_media=bool(url), show_above_text=True)


def guarded(method):
    @functools.wraps(method)
    async def wrapper(self, update, context):
        user, chat = update.effective_user, update.effective_chat
        if not user or not chat or getattr(update.effective_message, "sender_chat", None):
            return
        try:
            if not self.opened or self.closing:
                raise ValueError("The research module is not ready. Other bot commands remain available.")
            return await method(self, update, context)
        except ApplicationHandlerStop:
            raise
        except (ValueError, PermissionError) as exc:
            if update.callback_query:
                await self.answer(update.callback_query, str(exc)[:180], alert=True)
            else:
                await safe_reply(update.effective_message, str(exc))
        except Exception as exc:
            ref = await self.s.errors.record("research_extension", exc, chat.id)
            message = f"Research is temporarily unavailable. Your saved data is retained. Reference: {ref}"
            if update.callback_query:
                await self.answer(update.callback_query, message, alert=True)
            else:
                await safe_reply(update.effective_message, message)
    return wrapper


class Hub:
    def __init__(self, service):
        self.s = service
        self.settings = Settings.load(ROOT)
        self.folder = service.config.data_dir / "research_hub"
        self.store = Store(self.folder / "research.sqlite3")
        self.http = HTTP(self.store, self.settings)
        self.sources = Sources(self.http, self.store, self.settings, ROOT)
        self.publisher = Publisher(self.http, self.store, self.settings, self.folder)
        self.usernames = Usernames(self.http, self.store, self.settings)
        self.queue = asyncio.Queue(self.settings.queue_size)
        self.workers, self.running, self.busy, self.next_at = [], {}, set(), {}
        self.submission_lock = asyncio.Lock()
        self.scan_reserved = False
        self.closing = False
        self.opened = False
        self.last_maintenance = 0.0
        self.page_busy = set()
        self.panel_locks = {}

    async def open(self):
        await self.store.open()
        self.opened = True
        await self.http.open()
        self.workers = [asyncio.create_task(self.worker(), name=f"research_worker_{i}") for i in range(self.settings.workers)]
        LOG.info("Research extension %s ready | workers=%s | http_concurrency=%s | catalogue=%s",
                 VERSION, self.settings.workers, self.settings.http_concurrency, len(self.usernames.catalog))

    async def close(self):
        self.closing = True
        for task in list(self.running.values()) + self.workers:
            task.cancel()
        await asyncio.gather(*self.workers, *list(self.running.values()), return_exceptions=True)
        if self.opened:
            await self.store.execute("UPDATE jobs SET state='interrupted',updated=? WHERE state IN ('queued','running')", (time.time(),))
        await self.http.close()
        await self.store.close()
        self.opened = False

    async def answer(self, query, message=None, alert=False):
        try:
            await query.answer(message, show_alert=alert)
        except TelegramError:
            pass  # Expired callbacks must not stop navigation or a saved job.

    async def edit(self, chat, message_id, body, *, markup=None, url="", thread=None):
        kwargs = dict(parse_mode="HTML", reply_markup=markup, link_preview_options=preview(url))
        try:
            return await self.s.bot.edit_message_text(body, chat_id=chat, message_id=message_id, **kwargs)
        except BadRequest as exc:
            detail = str(exc).lower()
            if "not modified" in detail:
                return None
            if "message to edit not found" not in detail and "message can't be edited" not in detail:
                raise
            return await self.s.bot.send_message(chat, body, message_thread_id=thread, **kwargs)

    async def _news_photo(self, article):
        """Source image if validated and readable; otherwise a labelled local cover.

        Telegram image delivery is independent of third-party URL previews and
        Telegraph upload limits. Never present a generated illustration as an
        eyewitness photograph of the news event.
        """
        original = clean_url(article.get("media_image") or article.get("image") or "")
        if original and article.get("media_image_kind") != "illustration":
            try:
                async with asyncio.timeout(7):
                    doc = await self.http.request(original, limit=4_000_000)
                if doc.status == 200 and len(doc.body) < 4_000_000 and image_type(doc.body)[0]:
                    return doc.body, True
            except asyncio.CancelledError:
                raise
            except Exception:
                __import__('bot.behanc_v62862.reporting', fromlist=('swallowed',)).swallowed('bot/research_hub/runtime.py:158')
        return await asyncio.to_thread(self.publisher._draw_cover, article.get("title", "Research")), False

    async def _news_video(self, article):
        """Only fetch directly linked, bounded MP4s; never use unrelated stock footage.

        A publisher's iframe URL or adaptive/DRM playlist is NOT an MP4 upload.
        If the source cannot be downloaded in the budget, use its original image.
        """
        from urllib.parse import urlsplit
        import re
        if article.get("video_kind", "video") != "video":
            return None
        candidate = clean_url(article.get("video", ""))
        if not candidate or not re.search(r"\.mp4(?:$|[?#])", urlsplit(candidate).path + ('?' + urlsplit(candidate).query if urlsplit(candidate).query else ''), re.I):
            return None
        try:
            async with asyncio.timeout(9):
                doc = await self.http.request(candidate, limit=12_000_000)
            raw = doc.body
            if (doc.status == 200 and 1024 < len(raw) <= 12_000_000
                    and len(raw) >= 12 and raw[4:8] == b'ftyp'):
                return raw
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.debug('Video preview unavailable for source: %s', type(article.get('video')).__name__)
        return None

    async def edit_news_card(self, chat, message_id, body, buttons, article):
        """Edit one existing media card: verified original MP4 -> source photo -> cover.

        The text remains a linked HTML anchor, never an exposed telegra.ph URL.
        """
        if len(body) > 980:
            raise ValueError('The news caption exceeded Telegram limits.')
        video = await self._news_video(article)
        if video is not None:
            try:
                return await self.s.bot.edit_message_media(chat_id=chat, message_id=message_id,
                    media=InputMediaVideo(io.BytesIO(video), caption=body, parse_mode="HTML",
                                          filename="source_video.mp4", supports_streaming=True),
                    reply_markup=buttons)
            except BadRequest as exc:
                if 'not modified' in str(exc).lower():
                    return None
                LOG.info('Telegram rejected source MP4; falling back to article photo')
        raw, genuine = await self._news_photo(article)
        try:
            return await self.s.bot.edit_message_media(chat_id=chat, message_id=message_id,
                media=InputMediaPhoto(io.BytesIO(raw), caption=body,
                    parse_mode="HTML", filename="source.jpg" if genuine else "research_cover.png"),
                reply_markup=buttons)
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return None
            if genuine:
                raw = await asyncio.to_thread(self.publisher._draw_cover, article.get("title", "News"))
                return await self.s.bot.edit_message_media(chat_id=chat, message_id=message_id,
                    media=InputMediaPhoto(io.BytesIO(raw), caption=body,
                        parse_mode="HTML", filename="research_cover.png"), reply_markup=buttons)
            raise

    async def deliver(self, job, body, *, markup=None, url="", article=None):
        if job["payload"].get("news_photo"):
            target = job["payload"]["message"]
            if article is not None:
                try:
                    return await self.edit_news_card(job["chat"], target, body, markup, article)
                except BadRequest as exc:
                    LOG.warning("Photo navigation failed (%s), retaining current card", type(exc).__name__)
            # Status updates and errors only edit the existing photo caption.
            try:
                return await self.s.bot.edit_message_caption(chat_id=job["chat"],
                    message_id=target, caption=body if len(body) <= 950 else body[:850],
                    parse_mode="HTML", reply_markup=markup)
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    return None
                raise
        if job["payload"].get("panel_message"):
            existing = await self.store.panel(job["owner"], job["chat"])
            if existing and not existing["signature"].startswith("photo|"):
                return await self.edit(job["chat"], job["payload"]["message"], body, markup=markup, url=url)
            try:
                return await self.s.bot.edit_message_caption(chat_id=job["chat"],
                    message_id=job["payload"]["message"], caption=body, parse_mode="HTML", reply_markup=markup)
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    return None
                if not any(x in str(exc).lower() for x in ("not found", "can't be edited")):
                    raise
        return await self.edit(job["chat"], job["payload"]["message"], body, markup=markup, url=url,
                               thread=job["payload"].get("thread"))

    async def show_panel(self, update, body, markup, *, case=None, cases=None, message_id=None):
        """Upsert a single owner/chat dashboard; edit image/caption rather than flood.

        Existing text-only message panels can still be edited, for older versions.
        """
        owner, chat = update.effective_user.id, update.effective_chat.id
        old = await self.store.panel(owner, chat)
        target = message_id or (old["message"] if old else None)
        signature = (f'case:{case["id"]}:{case["payload"]["revision"]}:{case["state"]}'
                     if case else "list:" + ",".join(row["id"] for row in (cases or [])))
        lock = self.panel_locks.setdefault((owner, chat), asyncio.Lock())
        async with lock:
            is_photo = bool(update.callback_query and getattr(update.callback_query.message, "photo", None))
            if not is_photo and old and target == old["message"]:
                is_photo = str(old.get("signature", "")).startswith("photo|")
            raw = None
            if not target or not is_photo or not old or old.get("signature") != "photo|" + signature:
                raw = await asyncio.to_thread(render_dashboard, case, cases)
                from ..profile_brand_v616 import load_brand
                from ..photo_brand_v617 import branded_photo
                logo = await asyncio.to_thread(load_brand, self.s.config.data_dir, chat)
                if logo:
                    raw = await asyncio.to_thread(branded_photo, raw, logo)
            if target:
                try:
                    if is_photo:
                        if raw is None:
                            result = await self.s.bot.edit_message_caption(chat_id=chat, message_id=target,
                                caption=body, parse_mode="HTML", reply_markup=markup)
                        else:
                            result = await self.s.bot.edit_message_media(chat_id=chat, message_id=target,
                                media=InputMediaPhoto(raw, caption=body, parse_mode="HTML", filename="osint_dashboard.png"),
                                reply_markup=markup)
                        await self.store.save_panel(owner, chat, target, "photo|" + signature)
                        return result
                    # Older text panels remain usable without conversion or a new message.
                    result = await self.s.bot.edit_message_text(body, chat_id=chat, message_id=target,
                        parse_mode="HTML", reply_markup=markup, link_preview_options=preview(""))
                    await self.store.save_panel(owner, chat, target, "text|" + signature)
                    return result
                except BadRequest as exc:
                    if "not modified" in str(exc).lower():
                        return None
                    if not any(x in str(exc).lower() for x in ("not found", "can't be edited", "message to edit")):
                        raise
            if raw is None:
                raw = await asyncio.to_thread(render_dashboard, case, cases)
                from ..profile_brand_v616 import load_brand
                from ..photo_brand_v617 import branded_photo
                logo = await asyncio.to_thread(load_brand, self.s.config.data_dir, chat)
                if logo:
                    raw = await asyncio.to_thread(branded_photo, raw, logo)
            new_message = await self.s.bot.send_photo(chat_id=chat, photo=raw, caption=body,
                parse_mode="HTML", reply_markup=markup,
                message_thread_id=getattr(update.effective_message, "message_thread_id", None))
            await self.store.save_panel(owner, chat, new_message.message_id, "photo|" + signature)
            return new_message

    async def show_case(self, update, case, *, message_id=None):
        body, markup, _url = self.case_card(case)
        return await self.show_panel(update, body, markup, case=case, message_id=message_id)

    async def show_list(self, update, offset=0, state="all", *, message_id=None):
        owner, chat = update.effective_user.id, update.effective_chat.id
        body, markup = await self.list_card(owner, chat, offset, state)
        rows = await self.store.cases(owner, chat, state, offset)
        return await self.show_panel(update, body, markup, cases=rows, message_id=message_id)

    async def submit(self, update, kind, data):
        user, chat = update.effective_user, update.effective_chat
        async with self.submission_lock:
            if user.id in self.busy:
                raise ValueError("You already have research queued or running. See /research jobs.")
            wait = self.next_at.get(user.id, 0) - time.monotonic()
            if wait > 0:
                raise ValueError(f"Please wait {int(wait) + 1} seconds before starting another job.")
            if self.queue.full():
                raise ValueError("The research queue is full. Existing modules remain available; try again shortly.")
            if kind == "sherlock" and self.scan_reserved:
                raise ValueError("A catalogue scan is already queued or running. Other research commands remain available.")
            self.busy.add(user.id)
            if kind == "sherlock":
                self.scan_reserved = True
            try:
                panel_id = data.get("panel_message") or data.get("news_panel")
                news_photo = False
                if panel_id:
                    status_id = int(panel_id)
                    existing = await self.store.panel(user.id, chat.id)
                    is_photo_panel = bool((existing and existing["message"] == status_id
                                          and existing["signature"].startswith("photo|")) or
                                          (data.get("news_panel") and getattr(update.callback_query.message, "photo", None) or getattr(update.callback_query.message, "video", None)))
                    news_photo = bool(data.get("news_panel") and is_photo_panel)
                    if is_photo_panel:
                        await self.s.bot.edit_message_caption(chat_id=chat.id, message_id=status_id,
                            caption=mention(user) + "\n<b>OSINT / PROCESSING</b>\nPreparing the public research map...", parse_mode="HTML")
                    else:
                        await self.s.bot.edit_message_text(mention(user) + "\n<b>OSINT / PROCESSING</b>\nPreparing the public research map...",
                            chat_id=chat.id, message_id=status_id, parse_mode="HTML")
                    status_thread = getattr(update.effective_message, "message_thread_id", None)
                else:
                    status = await safe_reply(update.effective_message,
                        mention(user) + "\n<b>NEWS</b>\nPreparing Telegraph pages..." if kind == "news" else
                        mention(user) + "\n<b>Research queued</b>\nPreparing public sources...",
                        parse_mode="HTML")
                    status_id = status.message_id
                    status_thread = getattr(status, "message_thread_id", None)
                payload = {**data, "message": status_id,
                           "thread": status_thread, "mention": mention(user), "news_photo": news_photo}
                key = await self.store.new_job(user.id, chat.id, kind, payload)
                self.queue.put_nowait(key)
                self.next_at[user.id] = time.monotonic() + self.settings.telegram_cooldown
            except BaseException:
                self.busy.discard(user.id)
                if kind == "sherlock":
                    self.scan_reserved = False
                raise
        return key

    async def worker(self):
        while not self.closing:
            key = await self.queue.get()
            job = None
            try:
                job = await self.store.job(key)
                if not job or job["state"] != "queued":
                    continue
                await self.store.job_state(key, "running")
                task = asyncio.create_task(self.run_job(job), name="research_job_" + key)
                self.running[key] = task
                try:
                    async with asyncio.timeout(self.settings.job_timeout):
                        await task
                except asyncio.CancelledError:
                    await self.store.job_state(key, "interrupted" if self.closing else "cancelled")
                    if self.closing:
                        raise
                    try:
                        await self.deliver(job, "Research cancelled. Completed snapshots and case data remain saved.")
                    except TelegramError:
                        pass
                except Exception as exc:
                    await self.store.job_state(key, "failed")
                    ref = await self.s.errors.record("research_job", exc, job["chat"])
                    try:
                        await self.deliver(job, f"Research could not finish within the available source/time budget. Saved data remains in /research history. Reference: {ref}")
                    except TelegramError:
                        pass
                else:
                    await self.store.job_state(key, "done")
                if time.monotonic() - self.last_maintenance > 3600:
                    await self.store.maintenance()
                    self.last_maintenance = time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.error("Research worker recovered from %s", type(exc).__name__)
            finally:
                self.running.pop(key, None)
                if job:
                    self.busy.discard(job["owner"])
                    if job["kind"] == "sherlock":
                        self.scan_reserved = False
                self.queue.task_done()

    async def case_required(self, key, owner, chat):
        case = await self.store.case(key, owner, chat)
        if not case:
            raise PermissionError("Investigation unavailable for this user and chat.")
        return case

    def case_card(self, case):
        data, key = case["payload"], case["id"]
        body = (f'<b>INVESTIGATION / {esc(case["state"].upper())}</b>\n\n{esc(case["title"])}\n'
                f'<code>{key}</code>\nEvidence: {len(data["evidence"])} | Notes: {len(data["notes"])} | Revision: {data["revision"]}')
        if data.get("map_stale"):
            body += "\nThe public map is an older snapshot. Publish to update it."
        rows = [[Button("PUBLISH MAP", callback_data=f"rh:publish:{key}"), Button("FIND SOURCES", callback_data=f"rh:enrich:{key}")],
                [Button("SYNTHESIS", callback_data=f"rh:synth:{key}"), Button("MIND MAP", callback_data=f"rh:map:{key}")],
                [Button("ADD NOTE", callback_data=f"rh:note:{key}"), Button("ADD EVIDENCE", callback_data=f"rh:evidence:{key}")],
                [Button("EXPORT CASE", callback_data=f"rh:export:{key}"),
                 Button("CLOSE" if case["state"] == "open" else "REOPEN", callback_data=f'rh:state:{key}:{"closed" if case["state"] == "open" else "open"}')],
                [Button("MY INVESTIGATIONS", callback_data=f'rh:list:{case["owner"]}:0:all')]]
        if data.get("map_url"):
            body += '\n\n<a href="' + esc(data["map_url"]) + '">Open research map</a>'
            rows.insert(0, [Button("OPEN TELEGRAPH MAP", url=data["map_url"])])
        body += "\n\n<i>Public map: objective, route and public evidence. Notes stay outside Telegraph.</i>"
        return body, Markup(rows), data.get("map_url", "")

    def synthesis_card(self, case):
        report = synthesise_case(case)
        body = (f'<b>OSINT / EVIDENCE SYNTHESIS</b>\n\n{esc(case["title"])}\n'
                f'<code>{case["id"]}</code> | Revision: {report["revision"]}\n'
                f'Sources: {report["total_sources"]} | Domains: {report["domains"]} | Verified: {report["independently_verified"]}\n'
                f'Confidence: {report["confidence"]} | {report["status"]}\n\n'
                '5W1H / SIFT / ACH / Link analysis: not automatically verified.\n'
                'Gaps: competing hypotheses; primary-source dates; independent confirmation.\n\n'
                '<i>Absence of evidence is not evidence of absence. No identity or conduct is inferred.</i>')
        return body, Markup([[Button("RETURN TO CASE", callback_data=f'rh:case:{case["id"]}')],
            [Button("FIND SOURCES", callback_data=f'rh:enrich:{case["id"]}'),
             Button("PUBLISH MAP", callback_data=f'rh:publish:{case["id"]}')]])

    async def list_card(self, owner, chat, offset=0, state="all"):
        rows = await self.store.cases(owner, chat, state, offset)
        buttons = [[Button(("OPEN / " if row["state"] == "open" else "CLOSED / ") + row["title"][:42], callback_data="rh:case:" + row["id"])] for row in rows[:8]]
        navigation = []
        if offset:
            navigation.append(Button("PREVIOUS", callback_data=f"rh:list:{owner}:{max(0, offset-8)}:{state}"))
        if len(rows) > 8:
            navigation.append(Button("NEXT", callback_data=f"rh:list:{owner}:{offset+8}:{state}"))
        if navigation:
            buttons.append(navigation)
        buttons += [[Button("+ NEW INVESTIGATION", callback_data=f"rh:new:{owner}")],
                    [Button(s.upper(), callback_data=f"rh:list:{owner}:0:{s}") for s in ("all", "open", "closed")]]
        return ("<b>OSINT / INVESTIGATIONS</b>\n\nYour saved cases in this chat.\n"
                "Plan public searches, preserve sources and reopen investigations.\n\n"
                "Maps are published as unlisted public Telegraph pages. Use public identifiers and evidence.", Markup(buttons))

    async def create_case(self, update, objective):
        plan = make_plan(objective)
        case = await self.store.new_case(update.effective_user.id, update.effective_chat.id, plan["objective"], plan)
        panel = await self.show_case(update, case)
        # Publication edits the same dashboard, never creates a second case card.
        try:
            await self.submit(update, "publish", {"case": case["id"], "panel_message": panel.message_id if panel else (await self.store.panel(update.effective_user.id, update.effective_chat.id))["message"]})
        except ValueError:
            LOG.info("Research case %s saved; publication can be resumed in the panel", case["id"])
        return case

    async def prompt(self, update, action, case_id=None):
        if action == "new":
            instruction = "Reply with a public investigation objective (3–240 characters). A public Telegraph research map will be prepared."
        elif action == "note":
            instruction = "Reply with a note (up to 1500 characters). Notes are excluded from Telegraph; this Telegram chat still follows its normal visibility."
        else:
            instruction = "Reply with a public HTTPS source, optionally followed by | title. This evidence may appear on the public map."
        msg = await safe_reply(update.effective_message, mention(update.effective_user) + "\n" + instruction,
                               parse_mode="HTML", reply_markup=ForceReply(selective=True, input_field_placeholder="Reply here"))
        await self.store.prompt(update.effective_user.id, update.effective_chat.id, msg.message_id, action, case_id)

    async def add_evidence(self, case_id, owner, chat, raw):
        url, _, label = raw.partition("|")
        url = clean_url(url.strip())
        if not url:
            raise ValueError("Provide a public HTTPS source URL, optionally followed by | title.")
        return await self.store.change_case(case_id, owner, chat,
                    evidence=[{"url": url, "title": text(label, 180) or url, "recorded": stamp(),
                               "retrieved": "Not fetched; user-supplied link", "source": "User-supplied public evidence; not independently verified"}])

    @guarded
    async def osint(self, update, context):
        args = list(context.args or [])
        user, chat = update.effective_user.id, update.effective_chat.id
        if not args:
            return await self.show_list(update)
        action = args.pop(0).casefold()
        if action == "help":
            return await safe_reply(update.effective_message, HELP, parse_mode="HTML")
        if action in {"new", "criar"}:
            if not args:
                return await self.prompt(update, "new")
            return await self.create_case(update, " ".join(args))
        if action not in {"open", "publish", "enrich", "export", "close", "reopen", "note", "evidence", "synth", "map"}:
            return await self.create_case(update, " ".join(context.args))
        if not args:
            raise ValueError("Provide a CASE_ID. Use /research history to inspect saved investigations.")
        case = await self.case_required(args.pop(0), user, chat)
        if action in {"publish", "enrich"}:
            panel = await self.store.panel(user, chat)
            return await self.submit(update, action, {"case": case["id"],
                **({"panel_message": panel["message"]} if panel else {})})
        if action == "synth":
            body, buttons = self.synthesis_card(case)
            return await self.show_panel(update, body, buttons, case=case)
        if action == "map":
            return await self.show_case(update, case)
        if action == "export":
            return await self.send_case_export(case, update.effective_message)
        if action in {"close", "reopen"}:
            case = await self.store.change_case(case["id"], user, chat, state="closed" if action == "close" else "open")
        elif action == "note":
            if not args:
                return await self.prompt(update, "note", case["id"])
            case = await self.store.change_case(case["id"], user, chat, note=" ".join(args))
        elif action == "evidence":
            case = await self.add_evidence(case["id"], user, chat, " ".join(args))
        return await self.show_case(update, case)

    @guarded
    async def prompt_reply(self, update, context):
        msg = update.effective_message
        reply = msg.reply_to_message
        if not reply:
            return
        prompt = await self.store.take_prompt(update.effective_user.id, update.effective_chat.id, reply.message_id)
        if not prompt:
            return
        if prompt["action"] == "new":
            await self.create_case(update, msg.text)
        else:
            if prompt["action"] == "note":
                case = await self.store.change_case(prompt["case_id"], prompt["owner"], prompt["chat"], note=msg.text)
            else:
                case = await self.add_evidence(prompt["case_id"], prompt["owner"], prompt["chat"], msg.text)
            await self.show_case(update, case)
        # Remove the one-off ForceReply prompt if possible, leaving the reusable panel.
        try:
            await self.s.bot.delete_message(chat_id=update.effective_chat.id, message_id=reply.message_id)
        except TelegramError:
            pass
        raise ApplicationHandlerStop

    @guarded
    async def search(self, update, context):
        query = " ".join(context.args or []).strip()
        if not 2 <= len(query) <= 240:
            raise ValueError("The search command is disabled.")
        return await self.submit(update, "news", {"query": query})

    @guarded
    async def sherlock(self, update, context):
        raw = " ".join(context.args or [])
        username_variants(raw)
        return await self.submit(update, "sherlock", {"query": raw})

    @guarded
    async def domain(self, update, context):
        name = domain_name(" ".join(context.args or []))
        return await self.submit(update, "domain", {"query": name})

    async def cancel(self, key, owner, chat):
        job = await self.store.job(key)
        if not job or job["owner"] != owner or job["chat"] != chat:
            raise PermissionError("Job unavailable for this user and chat.")
        if job["state"] in {"queued", "running"}:
            await self.store.job_state(key, "cancelled")
            task = self.running.get(key)
            if task:
                task.cancel()

    @guarded
    async def research(self, update, context):
        args = list(context.args or [])
        action = args[0].lower() if args else "help"
        owner, chat = update.effective_user.id, update.effective_chat.id
        if action == "cancel" and len(args) == 2:
            await self.cancel(args[1], owner, chat)
            return await safe_reply(update.effective_message, "Cancellation recorded. Saved results remain available.")
        if action == "jobs":
            jobs = await self.store.jobs(owner, chat)
            body = "<b>YOUR RESEARCH JOBS</b>\n\n" + ("\n".join(f'<code>{r["id"]}</code> / {esc(r["kind"])} / {esc(r["state"])}' for r in jobs) or "No jobs yet.")
            body += "\n\nCancel: <code>/research cancel JOB_ID</code>\nInterrupted jobs are retained for review; they are never blindly replayed."
            return await safe_reply(update.effective_message, body, parse_mode="HTML")
        if action == "history":
            rows = await self.store.recent(owner, chat)
            buttons = [[Button(row["kind"].upper() + " / " + str(row["payload"].get("query", "Results"))[:36], callback_data="rh:page:" + row["id"] + ":0")] for row in rows]
            return await safe_reply(update.effective_message, "<b>SAVED RESEARCH</b>\nSnapshots remain available for seven days.", parse_mode="HTML", reply_markup=Markup(buttons) if buttons else None)
        if action in {"sources", "tools"}:
            body = ("<b>PUBLIC RESEARCH / SOURCE DIRECTORY</b>\n\n"
                    "DorkSearch PRO builds advanced Google queries in the browser; "
                    "Boitatá lists independent OSINT sites. Neither is represented as an official search API.\n\n"
                    "Search engines can return incomplete or stale results; verify original sources.")
            buttons = Markup([
                [Button("DORKSEARCH PRO", url="https://dorksearch.pro/"),
                 Button("BOITATÁ OSINT", url="https://boitata.app.br/osint")],
                [Button("GOOGLE ADVANCED", url="https://www.google.com/advanced_search")]])
            return await safe_reply(update.effective_message, body, parse_mode="HTML", reply_markup=buttons)
        if action == "dork":
            objective = " ".join(args[1:]).strip()[:180]
            if len(objective) < 3:
                raise ValueError("Use /research dork PUBLIC TOPIC to generate index queries.")
            # Query construction is passive and user-operated; no scraping or
            # automated querying of a third-party web interface.
            clean = objective.replace('"', ' ').replace("\n", " ")
            queries = [f'"{clean}"', f'"{clean}" site:gov.br',
                       f'"{clean}" filetype:pdf', f'"{clean}" site:org.br']
            buttons = [[Button(f"PUBLIC QUERY {i+1}", url=search_url(q))] for i, q in enumerate(queries)]
            buttons.append([Button("DORKSEARCH PRO", url="https://dorksearch.pro/"),
                            Button("BOITATÁ OSINT", url="https://boitata.app.br/osint")])
            body = ("<b>PUBLIC SEARCH QUERIES</b>\n\n" + esc(clean) + "\n\n" +
                    "\n".join(f'{i+1}. <code>{esc(q)}</code>' for i, q in enumerate(queries)) +
                    "\n\nOnly open, indexed material; results require independent verification.")
            return await safe_reply(update.effective_message, body, parse_mode="HTML", reply_markup=Markup(buttons))
        if action == "status":
            body = (f'<b>RESEARCH STATUS / {VERSION}</b>\nWorkers: {self.settings.workers}\n'
                    f'Running: {len(self.running)} | Queued: {self.queue.qsize()}\n'
                    f'HTTP concurrency: {self.settings.http_concurrency}\nSherlock catalogue: {len(self.usernames.catalog)} sites\n'
                    "Storage: separate SQLite WAL database\nPage navigation: saved links only; no new search\n\n"
                    "Source access, Telegraph previews and playable embeds depend on the publisher and Telegram.")
            return await safe_reply(update.effective_message, body, parse_mode="HTML")
        return await safe_reply(update.effective_message, HELP, parse_mode="HTML")

    async def session_card(self, session, page=0):
        data, key = session["payload"], session["id"]
        rows = []
        if session["kind"] == "news":
            items = data["items"]
            if not items:
                raise ValueError("This saved search has no results. Review /research history.")
            available = [idx for idx, article in enumerate(items)
                         if clean_url(article.get("page_url", "")) and article.get("page_verified")]
            if not available:
                body = (data["mention"] + "\n<b>NEWS / TELEGRAPH</b>\n\n"
                        "No Telegraph pages are currently available. Saved results remain in /research history.")
                return body, Markup([]), ""
            page = max(0, min(int(page), len(items) - 1))
            if page not in available:
                page = next((idx for idx in available if idx >= page), available[0])
            position = available.index(page)
            item = items[page]
            url = clean_url(item["page_url"])
            body = (data["mention"] + f'\n<b>NEWS / {position + 1} OF {len(available)}</b>\n\n'
                    f'<b>{esc(item["title"])}</b>\n{esc(item["source"])}\n'
                    f'<a href="{esc(url)}">Read on Telegraph</a>')
            next_index = available[(position + 1) % len(available)]
            rows.append([Button(f"{position + 1}/{len(available)}", callback_data=f"rh:page:{key}:{page}"),
                         Button("NEXT", callback_data=f"rh:page:{key}:{next_index}")])
        else:
            url = data.get("page_url", "")
            report = data["report"]
            if session["kind"] == "sherlock":
                counts = report["counts"]
                body = (data["mention"] + f'\n<b>SHERLOCK / PUBLIC USERNAME CHECK</b>\n\n'
                        f'Variants: {esc(", ".join(report["variants"]))}\nCatalogue: {report["catalogue_sites"]} sites\n'
                        f'Candidates: {counts.get("candidate",0)} | Not found: {counts.get("not_found",0)}\n'
                        f'Inconclusive: {counts.get("inconclusive",0)} | Skipped: {counts.get("skipped",0)}\n'
                        f'Elapsed: {report["elapsed"]}s\n\nA username match is a candidate for review, never proof of identity.')
                candidates = [row for row in report["rows"] if row["state"] == "candidate"]
                if not url:
                    body += "\n\n" + "\n".join(f'<a href="{esc(row["url"])}">{esc(row["site"])}</a>' for row in candidates[:6])
            else:
                body = (data["mention"] + f'\n<b>PASSIVE DOMAIN REPORT</b>\n\n{esc(report["query"])}\n'
                        f'DNS record types: {len(report["dns"])}\nRDAP: {"Available" if report["rdap"] else "Incomplete"}\n'
                        f'Certificate names: {len(report["certificates"])}\n'
                        f'Incomplete sources: {len(report["unavailable"])}\n\nNo active scan was performed.')
            if url:
                body += f'\n\n<a href="{esc(url)}">Open the Telegraph report</a>'
                rows += [[Button("OPEN TELEGRAPH REPORT", url=url)]]
            else:
                body += "\n\nPublic publication is temporarily unavailable. The complete report is saved and can be exported."
                rows += [[Button("PREPARE TELEGRAPH REPORT", callback_data=f"rh:retry:{key}")]]
        rows += [[Button("EXPORT RESULTS", callback_data=f"rh:download:{key}")]]
        return body, Markup(rows), url

    @guarded
    async def callback(self, update, context):
        q = update.callback_query
        parts = q.data.split(":")
        action, key = parts[1], parts[2]
        owner, chat = update.effective_user.id, update.effective_chat.id
        if action in {"new", "list"}:
            if str(owner) != key:
                raise PermissionError("This research panel is no longer available.")
            await self.answer(q)
            if action == "new":
                return await self.prompt(update, "new")
            offset = min(248, int(parts[3]))
            state = parts[4] if parts[4] in {"all", "open", "closed"} else "all"
            return await self.show_list(update, offset, state, message_id=q.message.message_id)
        if action in {"page", "retry", "download", "repair", "rebuild"}:
            session = await self.store.session(key, owner, chat)
            if not session:
                raise PermissionError("This result belongs to another user/chat or has expired. Open /research history.")
            await self.answer(q)
            if action == "retry":
                return await self.submit(update, "retry", {"session": key,
                    "news_panel": q.message.message_id})
            if action in {"repair", "rebuild"}:
                if session["kind"] != "news":
                    raise ValueError("Only news pages can be rebuilt here.")
                index = None if action == "rebuild" else int(parts[3])
                if index is not None and not 0 <= index < len(session["payload"]["items"]):
                    raise ValueError("Invalid article number.")
                return await self.submit(update, "repair", {"session": key, "index": index,
                    "news_panel": q.message.message_id})
            if action == "download":
                return await self.send_session_export(session, q.message)
            body, buttons, url = await self.session_card(session, int(parts[3]))
            # No provider or Telegraph API calls during page navigation.
            card_key = (chat, q.message.message_id)
            if card_key in self.page_busy:
                return
            self.page_busy.add(card_key)
            try:
                if session["kind"] == "news" and (getattr(q.message, "photo", None) or getattr(q.message, "video", None)):
                    clean = await self.s.bot.send_message(chat_id=chat, text=body,
                        parse_mode="HTML", reply_markup=buttons,
                        link_preview_options=preview(url),
                        message_thread_id=getattr(q.message, "message_thread_id", None))
                    try:
                        await self.s.bot.delete_message(chat_id=chat, message_id=q.message.message_id)
                    except TelegramError:
                        LOG.warning("Old illustrated news card could not be deleted")
                    return clean
                return await self.edit(chat, q.message.message_id, body, markup=buttons, url=url)
            finally:
                self.page_busy.discard(card_key)
        case = await self.case_required(key, owner, chat)
        await self.answer(q)
        if action in {"publish", "enrich"}:
            return await self.submit(update, action, {"case": key, "panel_message": q.message.message_id})
        if action == "synth":
            body, markup = self.synthesis_card(case)
            return await self.show_panel(update, body, markup, case=case, message_id=q.message.message_id)
        if action == "map":
            return await self.show_case(update, case, message_id=q.message.message_id)
        if action in {"note", "evidence"}:
            return await self.prompt(update, action, key)
        if action == "export":
            return await self.send_case_export(case, q.message)
        if action == "state":
            if parts[3] not in {"open", "closed"}:
                raise ValueError("Unknown case state.")
            case = await self.store.change_case(key, owner, chat, state=parts[3])
        return await self.show_case(update, case, message_id=q.message.message_id)

    async def send_case_export(self, case, message):
        path = await asyncio.to_thread(export_case, case, self.folder / "exports")
        with path.open("rb") as file:
            await message.reply_document(file, filename=f'osint_{case["id"]}.zip', caption="Complete case: JSON, report, PNG map and SHA-256 checksums. Includes saved notes.", do_quote=False)

    async def send_session_export(self, session, message):
        raw = await asyncio.to_thread(session_export, session)
        await message.reply_document(io.BytesIO(raw), filename=f'{session["kind"]}_{session["id"]}.zip', caption="Saved source snapshot, timestamps and complete results.", do_quote=False)

    async def publish_news(self, session, job, *, only_index=None, rebuild=False):
        """Checkpoint every item. No loss of a URL if post succeeded but GET failed.

        Published pages that need verification are not blindly recreated.
        Media errors cause a one-item fallback; rate-limiting pauses the whole
        queue and preserves the remaining items for the RETRY button.
        """
        data, rows = session["payload"], session["payload"]["items"]
        data.pop("publication_retry_at", None)
        if rebuild:
            chosen = range(len(rows)) if only_index is None else [only_index]
            for idx in chosen:
                rows[idx]["page_needs_repair"] = bool(rows[idx].get("page_url"))
                rows[idx]["page_verified"] = False
                for field in ("media_prepared", "page_error"):
                    rows[idx].pop(field, None)
        pause = False
        for i, article in enumerate(rows):
            if only_index is not None and i != only_index:
                continue
            if article.get("page_verified") and article.get("page_url"):
                continue
            article.setdefault("retrieved", stamp())
            try:
                await self.publisher.prepare_news_media(article)
                video = bool(clean_url(article.get("video", "")))
                image = bool(clean_url(article.get("media_image", "")))
                choices = [(True, True), (False, True), (False, False)]
                choices = list(dict.fromkeys((v and video, im and image) for v, im in choices))
                if video or image:
                    choices = [entry for entry in choices if any(entry)]
                if article.get("page_url") and not article.get("page_needs_repair"):
                    # Existing page: verification first, rather than issuing a
                    # second createPage for the same unverified publication.
                    mode = article.get("page_nodes_mode", [bool(video), bool(image)])
                    nodes = news_nodes(article, include_video=mode[0], include_image=mode[1])
                    await self.publisher.verify_page(article["page_url"], nodes)
                    article["page_verified"] = True
                    article.pop("page_error", None)
                else:
                    failure = None
                    for use_video, use_image in choices:
                        nodes = news_nodes(article, include_video=use_video, include_image=use_image)
                        for attempt in range(2):
                            try:
                                if article.get("page_url") and article.get("page_needs_repair"):
                                    try:
                                        url = await self.publisher.edit_page(article["page_url"], article["title"], nodes)
                                    except Unavailable as edit_exc:
                                        if edit_exc.reason != "publication_cannot_edit":
                                            raise
                                        # The previous token cannot modify this page.
                                        # Create a new one only when the user explicitly
                                        # asked to repair/rebuild it.
                                        article["page_url"] = ""
                                        url = await self.publisher.publish(article["title"], nodes, force=True)
                                else:
                                    url = await self.publisher.publish(article["title"], nodes, force=rebuild)
                                article["page_url"] = url
                                article.pop("page_needs_repair", None)
                                article["page_nodes_mode"] = [use_video, use_image]
                                article["page_verified"] = True
                                article.pop("page_error", None)
                                break
                            except PagePending as exc:
                                article["page_url"] = exc.url
                                article["page_nodes_mode"] = [use_video, use_image]
                                article["page_verified"] = False
                                article["page_error"] = exc.reason
                                article.pop("page_needs_repair", None)
                                failure = exc
                                break
                            except Unavailable as exc:
                                failure = exc
                                if exc.reason in {"publication_content_rejected", "publication_too_large"}:
                                    break  # Try without optional video/cover nodes.
                                if exc.reason in {"publication_unavailable", "temporarily_unavailable"} and attempt == 0:
                                    await asyncio.sleep(1)
                                    continue
                                raise
                        if article.get("page_url"):
                            break
                    if not article.get("page_url") and failure is not None:
                        raise failure
                mode = article.get("page_nodes_mode", [False, False])
                article["published_media"] = ("VIDEO + IMAGE" if all(mode) else
                                              "VIDEO" if mode[0] else
                                              "IMAGE" if mode[1] else "TEXT")
            except asyncio.CancelledError:
                raise
            except Unavailable as exc:
                article["page_error"] = exc.reason
                LOG.warning("Telegraph research item %d status=%s", i + 1, exc.reason)
                if exc.retry_at or exc.reason in {"rate_limited", "access_denied", "publication_paused", "temporarily_unavailable", "publication_unavailable"}:
                    data["publication_retry_at"] = exc.retry_at or time.time() + 90
                    pause = True
            except Exception as exc:
                article["page_error"] = type(exc).__name__
                LOG.exception("Research item %d failed without destroying the queue", i + 1)
            finally:
                await self.store.save_session(session["owner"], session["chat"], "news", data, session["id"])
            if pause:
                break
        await self.store.save_session(session["owner"], session["chat"], "news", data, session["id"])
        return session

    async def run_job(self, job):
        kind, payload = job["kind"], job["payload"]
        if kind in {"publish", "enrich"}:
            case = await self.case_required(payload["case"], job["owner"], job["chat"])
            if kind == "enrich":
                subject = case["payload"]["plan"].get("subject", case["title"])
                queries = (self.sources.news(subject), self.sources.github(subject))
                results = await asyncio.gather(*queries, return_exceptions=True)
                evidence = []
                for result in results:
                    if isinstance(result, dict):
                        evidence += result.get("items", [])[:10]
                    elif isinstance(result, list):
                        evidence += result
                clean = [{"title": item["title"], "url": item["url"], "retrieved": item.get("retrieved", stamp()), "source": item.get("source", "Public index")} for item in evidence if clean_url(item.get("url"))]
                case = await self.store.change_case(case["id"], job["owner"], job["chat"], evidence=clean)
            try:
                image = await self.publisher.map_image(case)
                url = await self.publisher.publish("OSINT route | " + case["title"], case_nodes(case, image))
                case = await self.store.change_case(case["id"], job["owner"], job["chat"], map_url=url, map_revision=case["payload"]["revision"])
            except Unavailable:
                body, buttons, url = self.case_card(case)
                body += "\n\nThe case and research route are saved. Publication is paused; use PUBLISH MAP later. The PNG map is available in EXPORT CASE."
            else:
                body, buttons, url = self.case_card(case)
            if payload.get("panel_message"):
                current = await self.store.panel(job["owner"], job["chat"])
                if current and current["message"] != payload["message"]:
                    return None  # A replacement panel was already created.
                signature = f'photo|case:{case["id"]}:{case["payload"]["revision"]}:{case["state"]}'
                raw = await asyncio.to_thread(render_dashboard, case, None)
                try:
                    done = await self.s.bot.edit_message_media(chat_id=job["chat"], message_id=payload["message"],
                        media=InputMediaPhoto(raw, caption=body, parse_mode="HTML", filename="osint_dashboard.png"),
                        reply_markup=buttons)
                    await self.store.save_panel(job["owner"], job["chat"], payload["message"], signature)
                    return done
                except BadRequest as exc:
                    LOG.warning("OSINT dashboard photo refresh failed: %s", str(exc)[:120])
            return await self.deliver(job, payload["mention"] + "\n" + body, markup=buttons, url=url)
        if kind == "news":
            data = await self.sources.news(payload["query"])
            data["mention"] = payload["mention"]
            if not data["items"]:
                return await self.deliver(job, payload["mention"] + "\nNo relevant news returned by the available sources. Try a shorter or more specific topic.")
            key = await self.store.save_session(job["owner"], job["chat"], "news", data)
            session = await self.store.session(key, job["owner"], job["chat"])
            session = await self.publish_news(session, job)
        elif kind in {"retry", "repair"}:
            session = await self.store.session(payload["session"], job["owner"], job["chat"])
            if not session:
                raise ValueError("Saved results expired. Run the search again.")
            if session["kind"] == "news":
                session = await self.publish_news(session, job,
                    only_index=payload.get("index") if kind == "repair" else None,
                    rebuild=kind == "repair")
            else:
                await self.publish_report(session)
        else:
            if kind == "sherlock":
                async def progress(done, total):
                    try:
                        await self.deliver(job, payload["mention"] + f'\n<b>Checking public usernames</b>\n{done}/{total} catalogue entries processed.\nDenied and uncertain sources are recorded separately.')
                    except TelegramError:
                        pass
                report = await self.usernames.scan(payload["query"], progress)
            elif kind == "domain":
                report = await self.sources.domain(payload["query"])
            else:
                raise ValueError("Unknown research job.")
            data = {"query": payload["query"], "mention": payload["mention"], "report": report, "page_url": ""}
            key = await self.store.save_session(job["owner"], job["chat"], kind, data)
            session = await self.store.session(key, job["owner"], job["chat"])
            await self.publish_report(session)
        selected = payload.get("index") if kind == "repair" else 0
        body, buttons, url = await self.session_card(session, selected or 0)
        # News is text-only in Telegram. Media belongs inside Telegraph pages.
        return await self.deliver(job, body, markup=buttons, url=url)

    async def publish_report(self, session):
        data = session["payload"]
        if not data.get("page_url"):
            report = data["report"]
            builder = username_nodes if session["kind"] == "sherlock" else domain_nodes
            try:
                data["page_url"] = await self.publisher.publish(session["kind"].title() + " | " + data["query"], builder(report, self.publisher.cover))
            except Unavailable as exc:
                data["publication_retry_at"] = exc.retry_at
            await self.store.save_session(session["owner"], session["chat"], session["kind"], data, session["id"])


def session_export(session):
    from hashlib import sha256
    data = session["payload"]
    # Telegram mention markup is presentation, not evidence.
    data = {k: v for k, v in data.items() if k != "mention"}
    files = {"results.json": json.dumps(data, ensure_ascii=False, indent=2).encode()}
    if session["kind"] == "sherlock":
        buf = io.StringIO(newline="")
        writer = csv.DictWriter(buf, fieldnames=["site", "username", "state", "reason", "url", "retrieved"], extrasaction="ignore")
        writer.writeheader()
        for row in data["report"]["rows"]:
            writer.writerow({k: ("'" + str(v) if str(v).startswith(("=", "+", "-", "@")) else v) for k, v in row.items()})
        files["sites.csv"] = buf.getvalue().encode("utf-8-sig")
    files["SHA256SUMS"] = "".join(sha256(body).hexdigest() + "  " + name + "\n" for name, body in files.items()).encode()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return out.getvalue()


def install(app, service):
    """Register unique commands only; keep every original handler object intact."""
    hub = Hub(service)
    async def synth_alias(update, context):
        context.args = ["synth", *(context.args or [])]
        return await hub.osint(update, context)
    registry = {"synth": synth_alias, "sherlock": hub.sherlock,
                "domain": hub.domain, "research": hub.research}
    installed = {name for group in app.handlers.values() for handler in group
                 if isinstance(handler, CommandHandler) for name in handler.commands}
    if installed.intersection(registry):
        raise RuntimeError("Research command collision; existing handlers were not replaced.")
    for name, callback in registry.items():
        app.add_handler(CommandHandler(name, callback))
    app.add_handler(CallbackQueryHandler(hub.callback, pattern=r"^rh:(?:new|list|case|synth|map|publish|enrich|note|evidence|export|state|page|retry|repair|rebuild|download):[A-Za-z0-9]+(?::[A-Za-z0-9]+){0,2}$"))
    app.add_handler(MessageHandler(filters.TEXT & filters.REPLY & ~filters.COMMAND, hub.prompt_reply), group=-8)
    from .. import command_directory, handlers
    entries = (
        command_directory.Entry("synth", "/synth CASE_ID", "Public evidence synthesis and uncertainty matrix."),
        command_directory.Entry("sherlock", "/sherlock username", "Public profile candidates from the Sherlock catalogue; JSON/CSV export."),
        command_directory.Entry("domain", "/domain example.org", "Passive public DNS, RDAP and certificate metadata."),
        command_directory.Entry("research", "/research help|history|jobs|status|cancel ID", "Research guide, snapshots and job control."),
    )
    names = set(registry)
    command_directory.CATALOG = tuple((category, tuple(e for e in rows if e.name not in (names | {"s", "osint"}))) for category, rows in command_directory.CATALOG)
    command_directory.CATALOG += (("PUBLIC RESEARCH", entries),)
    descriptions = {"synth": "Evidence synthesis and research gaps", "sherlock": "Check public username candidates", "domain": "Public DNS, RDAP and certificate report", "research": "Research history, jobs and help"}
    handlers.COMMON[:] = [(n, d) for n, d in handlers.COMMON if n not in (names | {"s", "osint"})]
    handlers.COMMON.extend(descriptions.items())
    return hub
