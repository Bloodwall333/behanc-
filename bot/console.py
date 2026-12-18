"""Behanc console: a plain scrolling log, one line per event.

    behanc 7.7
    01:12:03  info  Bot API conectada
    01:12:05  warn  Telegram pediu espera · aguardando
    01:12:09  erro  Falha ao entrar na call · RPC timeout

Standard library only. No animation, no alternate screen, no cursor moves:
the terminal just scrolls. Lines are written by one small thread that sleeps
on a queue (zero CPU while nothing happens), so neither the asyncio loop nor
a worker thread ever waits on a slow terminal. Anything else that prints to
the terminal (child processes, crash dumps) goes to logs/terminal.log.
Full detail always goes to logs/bot.log; the screen shows a short version.
"""
from __future__ import annotations

import atexit
import collections
import logging
import os
import queue
import re
import sys
import threading
import time
import unicodedata

ESC = "\x1b["
RESET = ESC + "0m"
BOLD = ESC + "1m"
DIM = ESC + "2m"
YELLOW = ESC + "33m"
RED = ESC + "31m"

HISTORY = 200       # last lines kept in memory (for callers and tests; nothing redraws them)
BACKLOG = 2000      # lines waiting for a stuck terminal; past this, new lines are dropped

_STOP = object()


def _label(level: int) -> tuple[str, str]:
    """(word, colour) for a level. Only warnings and errors get colour."""
    if level >= logging.ERROR:
        return "erro", RED
    if level >= logging.WARNING:
        return "warn", YELLOW
    return "info", ""


# --------------------------------------------------------------------------
# Text: one tidy line per log record.
# --------------------------------------------------------------------------
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SECRET = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")

# Known startup / runtime lines, rewritten as short sentences.
MILESTONES = (
    (re.compile(r"^STARTUP \| database"), "Abrindo banco de dados"),
    (re.compile(r"^Telegram API initialization succeeded"), "Bot API conectada"),
    (re.compile(r"^STARTUP \| services"), "Serviços carregados"),
    (re.compile(r"^STARTUP \| news"), "Notícias e automações prontas"),
    (re.compile(r"^STARTUP \| Telegram application"), "Aplicação iniciada"),
    (re.compile(r"^CORE77 \| POLLING OK"), "Polling ativo"),
    (re.compile(r"^CORE77 \| Telegram HTTP 429"), "Telegram pediu espera · aguardando"),
    (re.compile(r"^CORE77 \| falha de rede"), "Rede instável · tentando de novo"),
    (re.compile(r"^VOICE STARTUP \| scheduled"), "Chamada de voz agendada"),
    (re.compile(r"^Behanc started \| @(\w+)"), r"Behanc online · @\1"),
    (re.compile(r"^Bot encerrado"), "Behanc desligado · tudo fechado"),
    (re.compile(r"^MG50 AUDIO \| music_started"), "Música tocando na call"),
    (re.compile(r"^SCREEN TIMING \| stream initiated after ([0-9.]+)s"), r"Tela transmitindo · iniciou em \1 s"),
    (re.compile(r"^Call engine stopped \| exit=(\S+) \| reason=([^|]+)"), r"Motor de voz parou · \2"),
    (re.compile(r"^Recreating idle/video call engine"), "Motor de voz reciclado"),
    (re.compile(r"^Removed (\d+) stale media"), r"Limpeza · \1 pastas de mídia antigas removidas"),
)


def tidy(text) -> str:
    text = _SECRET.sub("‹token›", _ANSI.sub("", str(text)))
    # Names and titles come from Telegram users: drop every control character.
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C" or ch == " ")
    text = " ".join(text.split())
    return text[:1].upper() + text[1:] if text else text


def width(text: str) -> int:
    total = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def fit(text: str, cols: int) -> str:
    """Cut to the terminal width, counting wide characters (emoji, CJK) as 2."""
    if width(text) <= cols:
        return text
    out, used = [], 0
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if used + w > cols - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def describe(record: logging.LogRecord):
    """Return (text, level) for the screen, or None to keep it file-only.

    Shown: known milestones, lines marked tui=True, every warning and error."""
    try:
        message = record.getMessage()
    except Exception:
        message = str(record.msg)
    first = message.strip().splitlines()[0] if message.strip() else ""
    level = record.levelno
    if getattr(record, "tui", False):
        return tidy(first), level
    for pattern, replacement in MILESTONES:
        match = pattern.search(first)
        if match:
            return tidy(match.expand(replacement)), level
    if level >= logging.WARNING:
        if record.exc_info and record.exc_info[1] is not None:
            first = f"{first} · {type(record.exc_info[1]).__name__}"
        return tidy(first), level
    return None


# --------------------------------------------------------------------------
# Console
# --------------------------------------------------------------------------
class Console:
    def __init__(self, log_dir=None, stream=None, color=None):
        out = stream or sys.__stdout__
        try:
            self.tty = bool(out.isatty())
        except (AttributeError, ValueError):
            self.tty = False
        if color is None:
            color = self.tty and os.environ.get("TERM", "dumb") != "dumb" and "NO_COLOR" not in os.environ
        self.color = color
        self.out = out
        self.log_dir = log_dir
        self.lines = collections.deque(maxlen=HISTORY)
        self.lock = threading.Lock()
        self.phase = "iniciando"
        self.extra = {}
        self.errors = 0
        self._repeat = 0
        self._queue = None
        self.thread = None
        self._fd = None
        self._saved_fds = None

    # ---- formatting --------------------------------------------------------
    def format(self, stamp: str, text: str, level: int) -> str:
        word, colour = _label(level)
        if not self.color:
            return f"{stamp}  {word}  {text}\n"
        tag = f"{colour}{word}{RESET}" if colour else f"{DIM}{word}{RESET}"
        body = f"{colour}{text}{RESET}" if level >= logging.ERROR else text
        return f"{DIM}{stamp}{RESET}  {tag}  {body}\n"

    # ---- feeding -----------------------------------------------------------
    def push(self, text: str, level: int = logging.INFO) -> None:
        if not text:
            return
        if level is True or level is False:      # old callers: push(text, critical)
            level = logging.ERROR if level else logging.INFO
        stamp = time.strftime("%H:%M:%S")
        with self.lock:
            last = self.lines[-1] if self.lines else None
            if last and last[1] == text and last[2] == level:
                # Same line again: count it, print once. The count shows when something else comes.
                self.lines[-1] = (stamp, text, level, last[3] + 1)
                self._repeat += 1
                return
            out = ""
            if self._repeat:
                out = self.format(stamp, f"(repetiu ×{self._repeat + 1})", logging.INFO)
                self._repeat = 0
            self.lines.append((stamp, text, level, 1))
            if level >= logging.ERROR:
                self.errors += 1
            self._emit(out + self.format(stamp, text, level))

    def banner(self, version: str) -> None:
        title = f"behanc {version}"
        where = f"log completo em {os.path.join(str(self.log_dir), 'bot.log')}" if self.log_dir else ""
        if self.color:
            text = f"{BOLD}{title}{RESET}\n" + (f"{DIM}{where}{RESET}\n" if where else "") + "\n"
        else:
            text = f"{title}\n" + (f"{where}\n" if where else "") + "\n"
        self._emit(text)

    def set_phase(self, phase: str) -> None:
        self.phase = phase   # kept for callers; nothing is drawn

    def set(self, key: str, value) -> None:
        """Extra status field, kept for callers; not drawn."""
        if value is None:
            self.extra.pop(key, None)
        else:
            self.extra[key] = str(value)

    # ---- output ------------------------------------------------------------
    def _emit(self, data: str) -> None:
        if self._queue is not None:
            if self._queue.qsize() < BACKLOG:
                self._queue.put(data)
            return
        try:
            if self._fd is not None:
                self._write(data)
            else:
                self.out.write(data)
                self.out.flush()
        except (OSError, ValueError, AttributeError):
            pass

    def _write(self, data: str) -> None:
        raw = data.encode("utf-8", "replace")
        while raw:
            try:
                raw = raw[os.write(self._fd, raw):]
            except (BlockingIOError, InterruptedError):
                import select
                select.select([], [self._fd], [], 0.5)

    def _writer(self):
        q = self._queue
        while True:
            data = q.get()                       # sleeps here: no CPU while idle
            if data is _STOP:
                return
            try:
                self._write(data)
            except (OSError, TypeError, ValueError):
                return                           # terminal is gone; the bot keeps running

    # ---- lifecycle -----------------------------------------------------------
    def start(self, version: str | None = None) -> "Console":
        if self.thread is not None:
            return self
        if self.tty:
            try:
                self._fd = os.dup(self.out.fileno())
            except (OSError, AttributeError, ValueError):
                self._fd = None
        if self._fd is not None:
            self._redirect_strays()
            self._queue = queue.SimpleQueue()
            self.thread = threading.Thread(target=self._writer, name="behanc-console", daemon=True)
            self.thread.start()
            atexit.register(self.stop)
        if version:
            self.banner(version)
        return self

    def _redirect_strays(self):
        """Child processes and crash dumps go to logs/terminal.log, not between log lines."""
        if self.log_dir is None:
            return
        try:
            os.makedirs(self.log_dir, exist_ok=True)
            stray = os.open(os.path.join(str(self.log_dir), "terminal.log"),
                            os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            self._saved_fds = (os.dup(1), os.dup(2))
            os.dup2(stray, 1)
            os.dup2(stray, 2)
            os.close(stray)
        except OSError:
            self._saved_fds = None

    def stop(self) -> None:
        if self.thread is not None:
            if self._repeat:
                with self.lock:
                    self._queue.put(self.format(time.strftime("%H:%M:%S"), f"(repetiu ×{self._repeat + 1})", logging.INFO))
                    self._repeat = 0
            self._queue.put(_STOP)
            self.thread.join(timeout=2)
            self.thread = None
            self._queue = None
        if self._saved_fds is not None:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            for target, saved in zip((1, 2), self._saved_fds):
                try:
                    os.dup2(saved, target)
                    os.close(saved)
                except OSError:
                    pass
            self._saved_fds = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


class ConsoleHandler(logging.Handler):
    def __init__(self, console: Console):
        super().__init__(level=logging.INFO)
        self.console = console

    def emit(self, record):
        try:
            shown = describe(record)
            if shown:
                self.console.push(*shown)
        except Exception:
            pass  # the screen must never break logging


_console = None


def get() -> Console | None:
    return _console


def _version() -> str:
    try:
        from behanc import __version__
        return str(__version__)
    except Exception:
        return ""


def install(root_logger=None, log_dir=None) -> Console:
    """Replace terminal StreamHandlers with the console. File handlers stay."""
    global _console
    root = root_logger or logging.getLogger()
    for handler in list(root.handlers):
        if type(handler) is logging.StreamHandler:
            root.removeHandler(handler)
    _console = Console(log_dir=log_dir)
    root.addHandler(ConsoleHandler(_console))
    return _console.start(_version())


def install_command_feed(app) -> None:
    """Each command shows on screen as '/play · Nome'. Memory only, no I/O."""
    from telegram import Update
    from telegram.ext import TypeHandler

    feed = logging.getLogger("behanc.feed")

    async def seen(update, _context):
        message = update.effective_message
        text = getattr(message, "text", None) or ""
        if not text.startswith("/") or len(text) < 2:
            return
        name = text.split(None, 1)[0].split("@", 1)[0][:32]
        user = update.effective_user
        who = (getattr(user, "first_name", None) or "alguém")[:24]
        chat = update.effective_chat
        where = "privado" if getattr(chat, "type", "") == "private" else (getattr(chat, "title", None) or "grupo")[:24]
        feed.info("%s · %s · %s", name, who, where, extra={"tui": True})

    app.add_handler(TypeHandler(Update, seen, block=True), group=-3_000_001)


def milestone(logger, message, *args):
    """Log a line that also shows on screen."""
    logger.info(message, *args, extra={"tui": True})


if __name__ == "__main__":  # quick look: python3 -m bot.console
    logging.basicConfig(level=logging.INFO, handlers=[])
    con = install(log_dir="/tmp/behanc-console-demo")
    demo = logging.getLogger("demo")
    steps = ("STARTUP | database", "Telegram API initialization succeeded (attempt 1)",
             "STARTUP | services", "CORE77 | POLLING OK | atualização Telegram ativada",
             "VOICE STARTUP | scheduled after Bot API polling",
             "Behanc started | @behanc_bot | independent feeds")
    try:
        for step in steps:
            demo.info(step)
            time.sleep(0.4)
        demo.warning("CORE77 | Telegram HTTP 429 | retry 3s")
        demo.error("Falha ao entrar na call · RPC timeout")
        n = 0
        while True:
            n += 1
            milestone(demo, "/play · pedido %d", n)
            time.sleep(2.5)
    except KeyboardInterrupt:
        pass
    finally:
        con.stop()
