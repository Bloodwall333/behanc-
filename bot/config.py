"""Validated configuration and bot-wide media constants."""
from dataclasses import dataclass
from pathlib import Path
import os
import re

ROOT = Path(__file__).resolve().parent.parent
MEDIA = ("photo", "video", "sticker", "animation", "video_note", "voice", "audio", "document")
DEFAULT_MEDIA = list(MEDIA[:5])
LABELS = dict(zip(MEDIA, ("Photos", "Videos", "Stickers", "Animations", "Video messages", "Voice messages", "Audio", "Documents")))
MEDIA_NAMES = {"animation": "gifs", "video_note": "round videos", "sticker": "stickers", "photo": "photos", "video": "videos", "voice": "voice notes", "audio": "audio", "document": "files"}
MAX_DELAY = 47 * 3600
NEWS_INTERVAL = 360

@dataclass(frozen=True)
class Config:
    token: str
    data_dir: Path = ROOT / "data"
    log_dir: Path = ROOT / "logs"
    welcome_photo: Path | None = None
    news_interval: int = NEWS_INTERVAL
    retention_days: int = 30
    translation_email: str = ''
    libretranslate_url: str = ''
    libretranslate_key: str = ''
    pexels_key: str = ''
    video_max_mb: int = 18
    video_clip_seconds: int = 12

    @classmethod
    def load(cls):
        from .portable_env import load_runtime_env
        load_runtime_env()
        token = os.getenv("BOT_TOKEN", "").strip()
        if not re.fullmatch(r"[0-9]{5,15}:[A-Za-z0-9_-]{25,}", token):
            raise ValueError("Configure um BOT_TOKEN válido no arquivo .env.")
        value = os.getenv("WELCOME_PHOTO", "assets/welcome.jpg").strip()
        image = Path(value).expanduser() if value else None
        if image and not image.is_absolute():
            image = ROOT / image
        if image and image.is_file() and (image.stat().st_size > 10*1024*1024 or image.suffix.lower() not in (".jpg", ".jpeg", ".png")):
            raise ValueError("WELCOME_PHOTO must be a JPEG/PNG file no larger than 10 MB.")
        video_max = int(os.getenv('VIDEO_MAX_MB', '18'))
        video_seconds = int(os.getenv('VIDEO_CLIP_SECONDS', '12'))
        if not 2 <= video_max <= 45 or not 5 <= video_seconds <= 30:
            raise ValueError('VIDEO_MAX_MB: 2 a 45; VIDEO_CLIP_SECONDS: 5 a 30.')
        return cls(token=token, translation_email=os.getenv('MYMEMORY_EMAIL', '').strip(),
                   libretranslate_url=os.getenv('LIBRETRANSLATE_URL', '').strip(),
                   libretranslate_key=os.getenv('LIBRETRANSLATE_API_KEY', '').strip(),
                   pexels_key=os.getenv('PEXELS_API_KEY', '').strip(),
                   video_max_mb=video_max, video_clip_seconds=video_seconds, data_dir=Path(os.getenv("DATA_DIR", str(ROOT / "data"))).expanduser(),
                   log_dir=Path(os.getenv("LOG_DIR", str(ROOT / "logs"))).expanduser(),welcome_photo=image)

def parse_duration(value):
    match = re.fullmatch(r"\s*(\d{1,6}(?:\.\d{1,3})?)\s*([smh])\s*", value, re.I)
    if not match:
        raise ValueError("Use a duration such as 30s, 6m, or 1h (maximum: 47 hours).")
    seconds = int(float(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2].lower()])
    if not 10 <= seconds <= MAX_DELAY:
        raise ValueError("Choose a duration between 10 seconds and 47 hours.")
    return seconds

def validate_settings(payload):
    allowed = {"enabled", "delay_seconds", "media", "news_enabled", "games_enabled", "reports"}
    if not isinstance(payload, dict) or not payload or set(payload) - allowed:
        raise ValueError("Invalid configuration fields.")
    result = dict(payload)
    for key in ("enabled", "news_enabled", "games_enabled", "reports"):
        if key in result and type(result[key]) is not bool:
            raise ValueError(f"{key} must be a boolean.")
    if "delay_seconds" in result:
        if type(result["delay_seconds"]) is not int or not 10 <= result["delay_seconds"] <= MAX_DELAY:
            raise ValueError("The deletion timer must be between 10 seconds and 47 hours.")
    if "media" in result:
        types = result["media"]
        if not isinstance(types, list) or not types or len(types) > len(MEDIA) or any(type(m) is not str or m not in MEDIA for m in types):
            raise ValueError("Select at least one valid media type.")
        result["media"] = sorted(set(types))
    return result
