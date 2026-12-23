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

def test_deletion_report_is_in_english_with_ids():
    text = deletion_report([{"chat_id":-100123,"message_id":12,"status":"failed","media_type":"photo","thread_id":None}])
    assert "12" in text and "admin rights" in text and text.isascii()
