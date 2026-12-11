from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime, timezone
import html
import json
from pathlib import Path
import re
import secrets
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from ..network_safety import public_https_url


def uid():
    return secrets.token_hex(6)


def text(value, limit=500):
    from bs4 import BeautifulSoup
    return " ".join(BeautifulSoup(str(value or "")[:100_000], "html.parser").get_text(" ", strip=True).split())[:limit]


def esc(value):
    return html.escape(str(value), quote=True)


def clean_url(value):
    value = html.unescape(str(value or "").strip())
    if not public_https_url(value):
        return ""
    p = urlsplit(value)
    args = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
            if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}]
    return urlunsplit((p.scheme, p.netloc.lower(), p.path or "/", urlencode(args), ""))


def stamp(timestamp=None):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds") if timestamp else datetime.now(timezone.utc).isoformat(timespec="seconds")


def mention(user):
    label = "@" + user.username if user.username else (user.full_name or str(user.id))
    return f'<a href="tg://user?id={user.id}">{esc(label)}</a>'


def domain_name(value):
    value = str(value).strip().lower().rstrip(".")
    if "://" in value:
        value = urlsplit(value).hostname or ""
    try:
        value = value.encode("idna").decode("ascii")
    except UnicodeError:
        raise ValueError("Use a public domain such as example.org.") from None
    if (not re.fullmatch(r"(?=.{3,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value)
            or not public_https_url("https://" + value)):
        raise ValueError("Use a public domain such as example.org.")
    return value


@dataclass(frozen=True)
class Settings:
    workers: int = 2
    queue_size: int = 8
    http_concurrency: int = 4
    request_timeout: int = 9
    job_timeout: int = 300
    sherlock_timeout: int = 180
    news_limit: int = 20
    cache_seconds: int = 900
    telegram_cooldown: int = 10
    telegraph_interval: float = 2.0
    timezone: str = "America/Bahia"

    @classmethod
    def load(cls, root: Path):
        path = root / "research_options.json"
        values = json.loads(path.read_text("utf-8")) if path.exists() else {}
        allowed = {f.name for f in fields(cls)}
        if not isinstance(values, dict) or set(values) - allowed:
            raise ValueError("Invalid research_options.json fields.")
        bounds = {"workers": (1, 3), "queue_size": (1, 16), "http_concurrency": (1, 6),
                  "request_timeout": (3, 20), "job_timeout": (60, 600),
                  "sherlock_timeout": (30, 300), "news_limit": (1, 20),
                  "cache_seconds": (60, 86400), "telegram_cooldown": (3, 120)}
        for key, (low, high) in bounds.items():
            if key in values and (type(values[key]) is not int or not low <= values[key] <= high):
                raise ValueError(f"Research option {key}: {low}..{high}.")
        if "telegraph_interval" in values and (type(values["telegraph_interval"]) not in (int, float)
                or not 0.6 <= values["telegraph_interval"] <= 10):
            raise ValueError("Research telegraph_interval: 0.6..10 seconds.")
        from zoneinfo import ZoneInfo
        ZoneInfo(values.get("timezone", cls.timezone))
        return cls(**values)

