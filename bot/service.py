import asyncio
import html
import logging
from collections import defaultdict
from telegram import ReplyParameters
from telegram.constants import ChatMemberStatus
from telegram.error import BadRequest, Forbidden
from .config import validate_settings, ARABIC
from .errors import ErrorIndex, RateGate
from .workload import MediaWorkload

class Service:
    def __init__(self, config, db, bot):
        self.config, self.db, self.bot = config, db, bot
        self.errors = ErrorIndex(db)
        self.gate = RateGate()
        self.locks = defaultdict(asyncio.Lock)
        self.news = None
        self.games = None
        self.web = None
        self.translator = None
        self.videos = None
        self.publications = None
        self.automation = None
        self.voice = None
        self.music = None
        self.links = None
        self.screen_links = None
        self.screen = None
        self.workload = MediaWorkload()

    async def require_admin(self, user_id, chat_id, need_delete=False, need_pin=False):
        if chat_id >= 0:
            raise ValueError("Select a group, not a private chat.")
        try:
            # These independent Bot API calls run in parallel to reduce command
            # latency, but neither result is cached: permissions must be fresh.
            member, me = await asyncio.gather(
                self.bot.get_chat_member(chat_id, user_id),
                self.bot.get_chat_member(chat_id, self.bot.id))
        except (BadRequest,Forbidden) as exc:
            raise PermissionError("Unable to verify group access. Add the bot as an administrator.") from exc
        if member.status not in (ChatMemberStatus.OWNER,ChatMemberStatus.ADMINISTRATOR):
            raise PermissionError("Only verified group administrators can change settings.")
        if me.status not in (ChatMemberStatus.OWNER,ChatMemberStatus.ADMINISTRATOR):
            raise PermissionError("The bot must be a group administrator.")
        if need_delete and not getattr(me,"can_delete_messages",False):
            raise PermissionError("Grant the bot permission to delete messages.")
        if need_pin and not getattr(me,"can_pin_messages",False):
            raise PermissionError("Grant the bot permission to pin messages for news.")

    async def register(self, user_id, chat_id):
        await self.require_admin(user_id,chat_id)
        chat = await self.bot.get_chat(chat_id)
        if chat.type not in ("group","supergroup"):
            raise ValueError("Only groups and supergroups are supported.")
        return await self.db.ensure_group(chat_id,chat.title or str(chat_id),user_id)

    async def user_groups(self, user_id):
        rows = await self.db.query("SELECT g.chat_id FROM groups g JOIN bindings b ON b.chat_id=g.chat_id WHERE b.user_id=? AND g.active=1 ORDER BY g.updated_at DESC LIMIT 40",(user_id,))
        # Bound parallel verification to prevent 40 sequential Telegram API
        # round trips while preserving the database's presentation order.
        slots = asyncio.Semaphore(5)
        async def verified(row):
            async with slots:
                try:
                    await self.require_admin(user_id, row['chat_id'])
                    return await self.db.group(row['chat_id'])
                except (PermissionError, ValueError):
                    return None
        values = await asyncio.gather(*(verified(row) for row in rows))
        return [value for value in values if value is not None]

    async def apply(self, user_id, chat_id, payload, expected=None):
        patch = validate_settings(payload)
        async with self.locks[chat_id]:
            current = await self.db.group(chat_id)
            changes_live_queue = current and current["enabled"] and any(key in patch for key in ("delay_seconds","media"))
            await self.require_admin(user_id,chat_id,need_delete=bool(patch.get("enabled") or patch.get("news_enabled") or changes_live_queue))
            if not current:
                await self.register(user_id,chat_id)
            current = await self.db.configure(chat_id,patch,expected)
            await self.db.ensure_group(chat_id,user_id=user_id)
            try:
                await self.announce(current)
            except Exception as exc:
                await self.errors.record("status_delivery",exc,chat_id)
            logging.getLogger('media_guard').info('Configuração alterada | usuário=%s | grupo=%s | campos=%s', user_id,chat_id,','.join(patch))
            return current

    def status_arabic(self, cfg):
        state = "مفعّل" if cfg["enabled"] else "متوقف"
        media = "، ".join(ARABIC[m] for m in cfg["media"])
        return (f"<b>حالة الحذف التلقائي</b>: {state}\n"
                f"المدة: {cfg['delay_seconds']} ثانية\n"
                f"الوسائط: {media}\n"
                f"المجموعة: <code>{cfg['chat_id']}</code>\n"
                f"الأخبار: {'مفعّلة' if cfg['news_enabled'] else 'متوقفة'}\n"
                f"الألعاب: {'مفعّلة' if cfg['games_enabled'] else 'متوقفة'}")

    async def announce(self, cfg, thread_id=None):
        message = await self.bot.send_message(cfg["chat_id"],self.status_arabic(cfg),parse_mode="HTML",message_thread_id=thread_id)
        await self.db.execute("UPDATE groups SET control_id=?,control_thread=? WHERE chat_id=?",(message.message_id,thread_id,cfg["chat_id"]))
        return message

    async def report_reply(self, cfg, text):
        chat_id = cfg["chat_id"]
        if not cfg.get("control_id"):
            anchor = await self.announce(cfg, cfg.get("control_thread"))
            cfg["control_id"] = anchor.message_id
        try:
            return await self.bot.send_message(chat_id,text,parse_mode="HTML",message_thread_id=cfg.get("control_thread"),reply_parameters=ReplyParameters(message_id=cfg["control_id"]))
        except BadRequest as exc:
            if not any(term in str(exc).lower() for term in ("reply","replied","thread")):
                raise
            # The anchor or its forum topic may have been removed externally.
            anchor = await self.announce(cfg)
            cfg["control_id"], cfg["control_thread"] = anchor.message_id,None
            return await self.bot.send_message(chat_id,text,parse_mode="HTML",reply_parameters=ReplyParameters(message_id=anchor.message_id))

def escaped(value):
    return html.escape(str(value))
