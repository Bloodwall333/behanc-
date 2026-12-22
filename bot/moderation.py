import asyncio
from collections import Counter, defaultdict
from datetime import timedelta
import logging
import random
import time
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, InvalidToken
from .config import ARABIC

LOG = logging.getLogger("media_guard.deletion")
DELETE_DEADLINE_SECONDS = 48 * 3600 - 60  # Telegram limit with safety margin
MAX_TRANSIENT_ATTEMPTS = 10

def detect_media(message):
    # Telegram represents a GIF both as animation and as document.
    for key in ("animation","sticker","photo","video","video_note","voice","audio","document"):
        if getattr(message,key,None):
            return key
    return None

def retry_delay(exc, attempts):
    if isinstance(exc,RetryAfter):
        wait = exc.retry_after
        return (wait.total_seconds() if isinstance(wait,timedelta) else float(wait)) + 1
    return min(900,2 ** min(attempts+2,10)) + random.random()*2

def deletion_report(rows):
    """An Arabic deletion ledger with verified Telegram API outcomes only."""
    parts = ["<b>تقرير حذف الوسائط</b>", f"المجموعة: <code>{rows[0]['chat_id']}</code>"]
    deleted = [row for row in rows if row["status"] == "deleted"]
    parts.append(f"الرسائل المحذوفة بنجاح: <b>{len(deleted)}</b>")
    for status, label in (("deleted", "معرّفات الرسائل المحذوفة"),
                          ("missing", "رسائل غير موجودة ولم تحتسب كمحذوفة"),
                          ("failed", "تعذّر الحذف ويرجى مراجعة الصلاحيات")):
        selected = [row for row in rows if row["status"] == status]
        if selected:
            ids = ", ".join(str(row["message_id"]) for row in selected)
            parts.append(f"{label} ({len(selected)}):\n<code>{ids}</code>")
    if deleted:
        counts = Counter(row["media_type"] for row in deleted)
        parts.append(" | ".join(f"{ARABIC.get(kind,kind)}: {amount}" for kind, amount in counts.items()))
    topics = sorted({row["thread_id"] for row in rows if row.get("thread_id")})
    if topics:
        parts.append("الموضوعات: " + ", ".join(map(str, topics)))
    parts.append(time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()))
    return "\n\n".join(parts)

class Moderation:
    def __init__(self, service):
        self.s = service
        self.report_after = {}
        self.delete_pause = 0
        self.last_tick_at = 0.0
        self.last_completed_at = 0.0
        # Keep worker diagnostic status without modifying the unknown live bootstrap.
        if getattr(service, 'moderation', None) is None:
            service.moderation = self

    async def collect(self, update, context):
        message = update.effective_message
        chat = update.effective_chat
        if not message or not chat or chat.type not in ("group","supergroup"):
            return
        if message.from_user and message.from_user.id == self.s.bot.id:
            return
        kind = detect_media(message)
        if not kind:
            return
        if await self._delc_owns(chat.id):
            return
        async with self.s.locks[chat.id]:
            cfg = await self.s.db.group(chat.id)
            if not cfg or not cfg["active"] or not cfg["enabled"] or kind not in cfg["media"]:
                return
            sender_id = message.from_user.id if message.from_user else None
            if await self.s.db.is_exempt(chat.id,sender_id): return
            created = message.date.timestamp()
            if time.time()-created >= DELETE_DEADLINE_SECONDS:
                # Old updates can arrive after downtime; the Telegram 48h limit is terminal.
                # Do not persist the same expected age failure as a noisy incident.
                return
            await self.s.db.enqueue(chat.id,message.message_id,kind,created,created+cfg["delay_seconds"],message.message_thread_id,sender_user_id=sender_id)

    async def _delc_owns(self, chat_id):
        """Once /delc was used here its queue is the only timer; two queues ignored '/delc off'."""
        from .own_media_retention_v62713 import _retention
        try:
            return await _retention(self.s, chat_id) is not None
        except Exception as exc:
            LOG.debug('retention queue not readable: %s', type(exc).__name__)
            return False

    async def delete_one(self, row):
        """Telegram-confirmed, idempotent result; only retry transient failures.

        All database transitions run under the original per-chat lock so /delc
        changes cannot race this deletion inside a single process.
        """
        chat_id = row["chat_id"]
        async with self.s.locks[chat_id]:
            now = time.time()
            existing = await self.s.db.query(
                "SELECT * FROM pending WHERE chat_id=? AND message_id=?",
                (chat_id, row["message_id"]), one=True)
            if not existing or existing["due_at"] > now or existing["next_attempt"] > now:
                return
            row = existing
            # Preserve production's active-quiz photo protection (MG_QUIZ_MEDIA_GUARD_v62759).
            quiz_guard = getattr(self.s, 'quiz_photo_guard_v62759', None)
            if quiz_guard is not None and await quiz_guard.defer_if_active(row):
                return
            cfg = await self.s.db.group(chat_id)
            if not cfg:
                # Foreign keys normally prevent this case; do not spin forever.
                await self.s.db.execute("DELETE FROM pending WHERE chat_id=? AND message_id=?",
                                        (chat_id, row["message_id"]))
                return
            if row["kind"] == "media":
                if await self._delc_owns(chat_id):
                    await self.s.db.execute("DELETE FROM pending WHERE chat_id=? AND message_id=?",
                                            (chat_id, row["message_id"]))
                    return
                if not cfg["enabled"] or not cfg["active"] or row["media_type"] not in cfg["media"]:
                    return
                if await self.s.db.is_exempt(chat_id, row.get("sender_user_id")):
                    await self.s.db.execute("DELETE FROM pending WHERE chat_id=? AND message_id=?",
                                            (chat_id, row["message_id"]))
                    return
            remaining = row["created_at"] + DELETE_DEADLINE_SECONDS - now
            if remaining <= 0:
                await self.s.db.finish(row, "failed", "Telegram deletion deadline exceeded")
                return
            try:
                confirmed = await self.s.bot.delete_message(chat_id, row["message_id"])
            except RetryAfter as exc:
                delay = retry_delay(exc, row["attempts"])
                self.delete_pause = max(self.delete_pause, time.time() + delay)
                if delay >= remaining:
                    await self.s.db.finish(row, "failed", "Rate limit exceeds deletion deadline")
                else:
                    await self.s.db.retry(row, delay)
                LOG.warning("/delc rate limited | chat=%s | retry_seconds=%.1f", chat_id, delay)
            except BadRequest as exc:
                reason = str(exc).casefold()
                if "message to delete not found" in reason or "message not found" in reason:
                    await self.s.db.finish(row, "missing", "Message already absent")
                else:
                    # BadRequest is not a transport error. Repeated retries cannot
                    # fix age, invalid message IDs or missing administrator rights.
                    await self.s.db.finish(row, "failed", "Telegram rejected deletion: " + type(exc).__name__)
                    await self.s.errors.record("delete_rejected", exc, chat_id)
            except Forbidden as exc:
                await self.s.db.finish(row, "failed", "Bot cannot delete in this chat")
                # Do not disable the entire registered group as a side effect:
                # permissions can be repaired without losing its settings.
                await self.s.errors.record("delete_forbidden", exc, chat_id)
            except InvalidToken as exc:
                # BEHANC_INVALIDTOKEN_GUARD_V1
                # Keep pending rows intact; restart with a valid token.
                self.delete_pause = float('inf')
                if not getattr(self, '_invalid_token_logged', False):
                    self._invalid_token_logged = True
                    await self.s.errors.record('delete_invalid_token', exc, chat_id)
                return
            except (NetworkError, TelegramError) as exc:
                # In PTB RetryAfter, BadRequest and Forbidden were handled above.
                delay = retry_delay(exc, row["attempts"])
                if row["attempts"] + 1 >= MAX_TRANSIENT_ATTEMPTS or delay >= remaining:
                    await self.s.db.finish(row, "failed", "Transient delete retries exhausted")
                    await self.s.errors.record("delete_retries_exhausted", exc, chat_id)
                else:
                    await self.s.db.retry(row, delay)
                    if row["attempts"] in (2, 5):
                        LOG.warning("/delc transient failure | chat=%s | attempt=%s | reason=%s",
                                    chat_id, row["attempts"] + 1, type(exc).__name__)
            else:
                if confirmed is True:
                    await self.s.db.finish(row, "deleted")
                    self.last_completed_at = time.time()
                else:
                    await self.s.db.finish(row, "failed", "Unexpected non-success deletion response")

    async def status_counts(self, chat_id):
        """Lightweight counts to expose stuck queues without scanning media."""
        now = time.time()
        return await self.s.db.query("""SELECT
            COUNT(*) AS pending,
            COALESCE(SUM(CASE WHEN due_at <= ? AND next_attempt <= ? THEN 1 ELSE 0 END), 0) AS due,
            COALESCE(SUM(CASE WHEN attempts > 0 THEN 1 ELSE 0 END), 0) AS retrying
            FROM pending WHERE chat_id=? AND kind='media'""", (now, now, chat_id), one=True)

    async def flush_reports(self):
        rows = await self.s.db.query("SELECT * FROM audit WHERE reported=0 ORDER BY id LIMIT 240")
        batches = defaultdict(list)
        for row in rows:
            batches[row["chat_id"]].append(row)
        for chat_id, group in list(batches.items())[:4]:
            if self.report_after.get(chat_id,0) > time.time():
                continue
            cfg = await self.s.db.group(chat_id)
            if not cfg:
                continue
            group = group[:40]  # Bounded payload: remaining IDs are handled later.
            try:
                if cfg["reports"]:
                    await self.s.report_reply(cfg,deletion_report(group))
                ids = [r["id"] for r in group]
                await self.s.db.execute(f"UPDATE audit SET reported=1 WHERE id IN ({','.join('?' for _ in ids)})",ids)
                self.report_after[chat_id] = time.time()+10
            except Exception as exc:
                self.report_after[chat_id] = time.time()+max(30,retry_delay(exc,4))
                await self.s.errors.record("report_delivery",exc,chat_id)

    async def tick(self):
        self.last_tick_at = time.time()
        if time.time() >= self.delete_pause:
            # Bounded per-pass throughput; foreground handlers get loop time.
            started = time.monotonic()
            for row in await self.s.db.due(limit=32):
                await self.delete_one(row)
                if time.time() < self.delete_pause or time.monotonic() - started >= 2.0:
                    break
                await asyncio.sleep(0.03)
        await self.flush_reports()

    async def run(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.s.errors.record("cleanup_worker",exc)
            await asyncio.sleep(2)
