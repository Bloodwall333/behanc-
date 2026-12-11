"""PTB-enabled tests; skip automatically when runtime dependencies are absent."""
import pytest
pytest.importorskip("telegram")
pytest.importorskip("aiosqlite")
import json
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest
from bot.config import Config
from bot.database import Database
from bot.service import Service
from bot.handlers import Handlers, COMMON, ADMIN
from bot.moderation import Moderation, deletion_report
from bot.games import Games, winner, move
from bot.automation import Automation
from bot.publications import Publications
from bot.news import Article, canonical, normalized, parse_feed, check_feeds
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOT = {"id":999,"is_bot":True,"first_name":"Media Guard","username":"media_guard_fixture_bot"}
USER = {"id":123,"is_bot":False,"first_name":"Tester"}
NON_ADMIN = {"id":456,"is_bot":False,"first_name":"Viewer"}
CHAT = {"id":-100123,"type":"supergroup","title":"Test Group"}

class TelegramTransport(BaseRequest):
    def __init__(self):
        self.calls = []
        self.mid = 900
    @property
    def read_timeout(self):
        return 5
    async def initialize(self):
        pass
    async def shutdown(self):
        pass
    async def do_request(self, url, method, request_data=None, **kwargs):
        api = url.rsplit("/", 1)[-1]
        params = request_data.parameters if request_data else {}
        self.calls.append((api, params))
        if api == "getMe":
            response = BOT
        elif api == "getChat":
            response = {**CHAT,"accent_color_id":0,"max_reaction_count":3,"accepted_gift_types":{"unlimited_gifts":True,"limited_gifts":True,"unique_gifts":True,"premium_subscription":True,"gifts_from_channels":True}}
        elif api == "getChatMember":
            target = params["user_id"]
            member = NON_ADMIN if target == 456 else BOT if target == 999 else USER
            response = {"status":"member" if target == 456 else "administrator", "user":member}
            if target != 456:
                response.update({"can_be_edited":True,"is_anonymous":False,"can_manage_chat":True,
                                 "can_delete_messages":True,"can_pin_messages":True,"can_manage_video_chats":False,
                                 "can_restrict_members":False,"can_promote_members":False,
                                 "can_change_info":False,"can_invite_users":False,
                                 "can_post_stories":False,"can_edit_stories":False,"can_delete_stories":False})
        elif api in ("sendMessage", "editMessageText", "sendPhoto"):
            self.mid += 1
            chat_id = int(params["chat_id"])
            response = {"message_id":params.get("message_id",self.mid),"date":int(time.time()),
                        "chat":CHAT if chat_id < 0 else {"id":chat_id,"type":"private","first_name":"Tester"},
                        "from":BOT}
            if api == "sendPhoto":
                response["photo"] = [{"file_id":"test_file", "file_unique_id":"unique", "width":100,"height":100}]
                response["caption"] = params.get("caption", "")
            else:
                response["text"] = params["text"]
        else:
            response = True
        return 200, json.dumps({"ok":True,"result":response}).encode()

def command(text, number=1, private=False, user=None):
    actor = user or USER
    token = text.split()[0]
    return {"update_id":number,"message":{"message_id":number,"date":int(time.time()),
            "chat":{"id":actor["id"],"type":"private","first_name":actor["first_name"]} if private else CHAT,
            "from":actor,"text":text,"entities":[{"type":"bot_command","offset":0,"length":len(token)}]}}

@pytest.mark.asyncio
async def test_telegram_admin_controls_members_see_only_member_commands(tmp_path):
    transport = TelegramTransport()
    cfg = Config(token="123456789:" + "x"*35, data_dir=tmp_path)
    db = Database(tmp_path/"bot.db")
    await db.open()
    app = Application.builder().token(cfg.token).request(transport).get_updates_request(TelegramTransport()).build()
    service = Service(cfg,db,app.bot)
    service.games = Games(service)
    service.publications = Publications(service)
    service.automation = Automation(service,None)
    class FakeNews:
        async def cycle(self, chat_id):
            return 0
    service.news = FakeNews()
    mod = Moderation(service)
    handlers = Handlers(service)
    handlers.install(app, mod)
    errors = []
    async def capture(update, context):
        errors.append(str(context.error))
    app.add_error_handler(capture)
    try:
        async with app:
            await handlers.publish_commands()
            assert any(api == "setMyCommands" for api,_ in transport.calls)
            await app.process_update(Update.de_json(command("/start", private=True), app.bot))
            assert any("MEDIA GUARD" in p.get("text", "") for api,p in transport.calls if api == "sendMessage")
            await app.process_update(Update.de_json(command("/delc 6m", 2), app.bot))
            assert (await db.group(CHAT["id"]))["delay_seconds"] == 360
            assert (await db.group(CHAT["id"]))["enabled"]
            assert any("حالة الحذف" in p.get("text", "") for api,p in transport.calls if api == "sendMessage")
            await app.process_update(Update.de_json(command("/delc off", 3, user=NON_ADMIN), app.bot))
            assert (await db.group(CHAT["id"]))["enabled"]
            await app.process_update(Update.de_json(command("/start", 4, private=True), app.bot))
            personal = [(api,p) for api,p in transport.calls if api == "setMyCommands" and p.get("scope",{}).get("chat_id") == 123]
            assert personal and len(personal[-1][1]["commands"]) == len(COMMON) + len(ADMIN)
            await app.process_update(Update.de_json(command("/start", 5, private=True, user=NON_ADMIN), app.bot))
            viewer = [(api,p) for api,p in transport.calls if api == "setMyCommands" and p.get("scope",{}).get("chat_id") == 456]
            assert viewer and len(viewer[-1][1]["commands"]) == len(COMMON)
            await app.process_update(Update.de_json(command("/delc 7m", 9, private=True), app.bot))
            assert (await db.group(CHAT["id"]))["delay_seconds"] == 420
            photo = {"update_id":6,"message":{"message_id":6,"date":int(time.time())-500,"chat":CHAT,"from":USER,
                "photo":[{"file_id":"fixture","file_unique_id":"fixture_unique","width":200,"height":200}]}}
            await app.process_update(Update.de_json(photo,app.bot))
            await mod.tick()
            row = await db.query("SELECT * FROM audit WHERE message_id=6", one=True)
            assert row and row["status"] == "deleted"
            await app.process_update(Update.de_json(command("/news status", 7), app.bot))
            assert any("NEWS: OFF" in p.get("text", "") for api,p in transport.calls if api == "sendMessage")
            assert not errors
    finally:
        await db.close()

def test_games_and_multilingual_news():
    board = ["X", "X", "X", "O", "", "", "", "", ""]
    assert winner(board) == "X"
    data = {"board":[""]*9,"players":{},"turn":"X"}
    assert move(data,123,"First",0) is None
    with pytest.raises(ValueError):
        move(data,123,"First",1)
    assert move(data,456,"Second",1) is None
    assert Article("العالم اليوم", "https://example.com/a", "Source", time.time()).key != Article("你好世界", "https://example.com/b", "Source", time.time()).key
    assert normalized("Eleições mundiais")
    assert canonical("https://www.example.com/test?utm_source=rss&key=1") == "https://www.example.com/test?key=1"
    now = time.time()
    fresh = format_datetime(datetime.fromtimestamp(now-60,timezone.utc))
    rss = f'<rss><channel><item><title>Notícias importantes</title><link>https://example.com/story</link><pubDate>{fresh}</pubDate></item></channel></rss>'
    result = parse_feed(rss.encode(), "Fixture", now)
    assert result and result[0].title == "Notícias importantes"
    assert check_feeds(ROOT/"feeds.json")

def test_arabic_report_no_emojis():
    text = deletion_report([{"chat_id":-100123,"message_id":12,"status":"deleted","media_type":"photo","thread_id":None}])
    assert "12" in text and "المحذوفة" in text
