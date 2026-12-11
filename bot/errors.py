import hashlib
import logging
import re
from collections import deque
import time
import os

TOKEN_PATTERN = re.compile(r"(?<![0-9])\d{5,15}:[A-Za-z0-9_-]{25,}")

def redact(value):
    text = TOKEN_PATTERN.sub("[REDACTED TOKEN]", str(value))
    for key in ('VOICE_SESSION_STRING', 'VOICE_API_HASH', 'BOT_TOKEN', 'LIBRETRANSLATE_API_KEY', 'PEXELS_API_KEY'):
        secret = os.getenv(key, '')
        if secret:
            text = text.replace(secret, '[REDACTED]')
    return re.sub(r"(authorization)([\s:=]+)[^\n]+", r"\1\2[REDACTED]", text, flags=re.I)

class RedactFilter(logging.Filter):
    """Kept for compatibility. It no longer touches exc_info: mutating the
    shared record stripped the exception type from every other handler
    (console, incident reports), which then showed 'exception not present'."""
    def filter(self, record):
        return True


class RedactingFormatter(logging.Formatter):
    """Redacts secrets in the formatted line, traceback included."""
    def format(self, record):
        return redact(super().format(record))


class ErrorIndex:
    def __init__(self, db):
        self.db = db
        self.logger = logging.getLogger("media_guard")
        self._log_last = {}
        self._log_suppressed = {}

    async def record(self, category, error, chat_id=None):
        detail = redact(f"{type(error).__name__}: {error}")[:1200]
        fingerprint = hashlib.sha256(f"{category}|{chat_id}|{detail}".encode()).hexdigest()[:20]
        now = time.monotonic()
        last = self._log_last.get(fingerprint, 0.0)
        if not last or now - last >= 60:
            suppressed = self._log_suppressed.pop(fingerprint, 0)
            self.logger.warning('Issue recorded | category=%s | group=%s | detail=%s | repeated=%s',
                                category, chat_id, detail, suppressed)
            self._log_last[fingerprint] = now
        else:
            self._log_suppressed[fingerprint] = self._log_suppressed.get(fingerprint, 0) + 1
        if len(self._log_last) >= 2048:
            self._log_last = {key: value for key, value in self._log_last.items() if now-value < 60}
            self._log_suppressed = {key: value for key, value in self._log_suppressed.items()
                                    if key in self._log_last}
        try:
            await self.db.error(fingerprint,category,detail,chat_id)
        except Exception as exc:
            self.logger.error("Falha ao registrar erro: %s",redact(exc))
        return fingerprint

class RateGate:
    def __init__(self):
        self.entries = {}
    def allow(self, key, limit=8, window=10):
        now = time.monotonic()
        if len(self.entries) > 5000:
            self.entries = {k:v for k,v in self.entries.items() if v and now-v[-1]<60}
        q = self.entries.setdefault(key,deque())
        while q and q[0] <= now-window:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True
