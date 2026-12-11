"""Dependency-free checks for critical configuration and schema invariants."""
import ast
import re
import sqlite3
from pathlib import Path
import pytest
from bot.config import Config, NEWS_INTERVAL, MEDIA, parse_duration, validate_settings

ROOT = Path(__file__).resolve().parents[1]

def test_news_cycle_is_six_minutes():
    assert NEWS_INTERVAL == 360
    assert Config(token="12345:" + "x" * 30).news_interval == 360

def test_duration_parser_and_strict_settings():
    assert parse_duration("6m") == 360
    assert parse_duration("7m") == 420
    assert parse_duration("1h") == 3600
    for invalid in ("0s", "48h", "abc", "-5m"):
        with pytest.raises(ValueError):
            parse_duration(invalid)
    with pytest.raises(ValueError):
        validate_settings({"enabled": 1})
    with pytest.raises(ValueError):
        validate_settings({"adult_game": True})
    with pytest.raises(ValueError):
        validate_settings({"media": []})
    assert validate_settings({"media": ["photo", "photo", "video"]})["media"] == ["photo", "video"]

def test_schema_clean_and_database_constraints():
    source = (ROOT / "bot/database.py").read_text()
    tree = ast.parse(source)
    schema = next(node.value.value for node in tree.body if isinstance(node, ast.Assign)
                  and any(isinstance(t, ast.Name) and t.id == "SCHEMA" for t in node.targets))
    conn = sqlite3.connect(":memory:")
    conn.executescript(schema)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"groups", "pending", "audit", "games", "news_state"}.issubset(tables)
    assert "players" not in tables
    assert "adult_game" not in {r[1] for r in conn.execute("PRAGMA table_info(groups)")}
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 6

def test_no_minigame_ranking_or_emojis_in_python():
    for path in (ROOT / "bot").glob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert not re.search(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\ufe0f\u200d]", source), path
    handlers = (ROOT / "bot/handlers.py").read_text()
    assert '"top"' not in handlers and '"toppei"' not in handlers
    assert '"jogoadulto"' not in handlers
    assert "BotCommandScopeAllChatAdministrators" in handlers
    assert "BotCommandScopeAllGroupChats" in handlers
    assert "MiniApp" not in handlers and "WebApp" not in handlers
    assert "WELCOME_PHOTO" in (ROOT / "bot/config.py").read_text()


def test_documented_command_coverage():
    module = ast.parse((ROOT / "bot/handlers.py").read_text())
    assignment = {node.targets[0].id: ast.literal_eval(node.value) for node in module.body
                  if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                  and node.targets[0].id in {"COMMON", "ADMIN", "MEMBER_HELP", "ADMIN_HELP"}}
    for name, description in assignment["COMMON"]:
        assert "/" + name in assignment["MEMBER_HELP"], name
        assert len(description) <= 256
    for name, description in assignment["ADMIN"]:
        assert "/" + name in assignment["ADMIN_HELP"], name
        assert len(description) <= 256
    assert not (ROOT / "web").exists()
    assert not (ROOT / "bot/webapp.py").exists()


def test_real_rss_parser_offline_multilingual_and_freshness():
    """Compile the production parser without importing optional Telegram packages."""
    import hashlib
    import html
    import time
    import unicodedata
    from dataclasses import dataclass
    from datetime import datetime, timezone
    from email.utils import format_datetime, parsedate_to_datetime
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
    from defusedxml import ElementTree

    source = ast.parse((ROOT / "bot/news.py").read_text())
    selected = [node for node in source.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))
                and node.name in {"plain", "normalized", "canonical", "Article", "parse_feed"}]
    scope = {"hashlib":hashlib,"html":html,"time":time,"re":re,"unicodedata":unicodedata,
             "dataclass":dataclass,"datetime":datetime,"timezone":timezone,"parsedate_to_datetime":parsedate_to_datetime,
             "urlsplit":urlsplit,"urlunsplit":urlunsplit,"parse_qsl":parse_qsl,"urlencode":urlencode,"ElementTree":ElementTree,"clean":__import__("bot.translation", fromlist=["clean"]).clean}
    exec(compile(ast.Module(body=selected, type_ignores=[]), "news_parser", "exec"), scope)
    now = time.time()
    today = format_datetime(datetime.fromtimestamp(now - 100, timezone.utc))
    stale = format_datetime(datetime.fromtimestamp(now - 172800, timezone.utc))
    xml = f"""<rss><channel>
    <item><title>Notícias importantes</title><link>https://example.org/one</link><pubDate>{today}</pubDate></item>
    <item><title>العالم العربي</title><link>https://example.org/two</link><pubDate>{today}</pubDate></item>
    <item><title>Old item</title><link>https://example.org/three</link><pubDate>{stale}</pubDate></item>
    <item><title>Unsafe link</title><link>javascript:alert(1)</link><pubDate>{today}</pubDate></item>
    </channel></rss>"""
    articles = scope["parse_feed"](xml.encode("utf-8"), "Test publisher", now)
    assert len(articles) == 2
    assert articles[0].title == "Notícias importantes"
    assert articles[1].title == "العالم العربي"
    assert articles[0].key != articles[1].key
    assert scope["canonical"]("https://example.org/a?utm_source=feed") == "https://example.org/a"
