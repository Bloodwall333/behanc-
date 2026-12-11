"""Behanc console: a walking figure on top, a live log tail below.

Designed for Termux / Ubuntu (PRoot) on a tablet, standard library only.

* One daemon thread draws at a fixed rate. It never touches the asyncio loop,
  so a stalled loop cannot freeze the screen and the bot never waits on it.
* The figure is a person in profile walking in place at the centre, drawn
  with flowing code characters, 16-frame cycle computed from joint angles.
  It scales with the terminal as a whole and is never squeezed: if the
  terminal is too small for it, it is hidden instead of deformed.
* Log lines fill every row left below the figure (at least 5). New lines enter
  at the bottom and the oldest leaves at the top.
* White for normal lines, red for errors. Routine noise stays in logs/bot.log.
* Anything else that prints to the terminal (warnings, child processes, crash
  dumps) is redirected to logs/terminal.log so it cannot tear the layout.
"""
from __future__ import annotations

import atexit
import collections
import logging
import math
import os
import re
import sys
import threading
import time
import unicodedata

ESC = "\x1b["
WHITE = ESC + "97m"
RED = ESC + "1;91m"
SOFT = ESC + "37m"
GREY = ESC + "90m"
EDGE = ESC + "1;97m"
BODY = ESC + "37m"
FAR = ESC + "90m"
RESET = ESC + "0m"
HIDE, SHOW = ESC + "?25l", ESC + "?25h"
ALT_ON, ALT_OFF = ESC + "?1049h", ESC + "?1049l"
CLEAR_ALL = ESC + "2J" + ESC + "3J" + ESC + "H"
CLEAR_LINE = ESC + "2K"
WRAP_OFF, WRAP_ON = ESC + "?7l", ESC + "?7h"

MIN_LOG_LINES = 5
HISTORY = 400


# --------------------------------------------------------------------------
# Figure: a person in profile, walking in place, drawn with code characters.
# The pose is a set of capsules (head, torso, limbs) evaluated per terminal
# cell, so the figure scales to any height without changing its proportions.
# --------------------------------------------------------------------------
CODE = "01{}[]()<>;:=+-*/#$%&@0xFFdefasyncawaitreturnimportclassself"
CYCLE = 16
FIG_W_UNITS = 72.0   # figure box, in body units
FIG_H_UNITS = 104.0


def _seg(px, py, ax, ay, bx, by):
    vx, vy = bx - ax, by - ay
    length = vx * vx + vy * vy
    t = 0.0 if not length else max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / length))
    return math.hypot(px - ax - t * vx, py - ay - t * vy)


def _limb(x, y, a1, l1, a2, l2):
    kx, ky = x + l1 * math.sin(a1), y + l1 * math.cos(a1)
    return (x, y, kx, ky), (kx, ky, kx + l2 * math.sin(a2), ky + l2 * math.cos(a2))


def _pose(phase):
    """(far limbs, body, near limbs) as ('c', x, y, r) circles or ('s', seg, radius)."""
    cx = 33.0
    hy = 9.0 - 1.6 * abs(math.sin(phase))  # the body rises mid-stride
    body = [('c', cx, hy, 10.0),
            ('s', (cx, hy + 8, cx + 0.5, hy + 14), 4.4),
            ('s', (cx + 0.5, hy + 20, cx + 1.0, hy + 38), 10.5)]
    hip, shoulder = (cx + 1.0, hy + 42), (cx + 0.8, hy + 19)
    near, far = [], []
    for side, store in ((0, near), (1, far)):
        p = phase + side * math.pi
        s = math.sin(p)
        thigh = 0.5 * s
        shin = thigh - max(0.0, math.sin(p - 1.2))       # knee folds on the back swing
        a, b = _limb(*hip, thigh, 21, shin, 21)
        fx, fy = b[2], b[3]
        store += [('s', a, 7.0), ('s', b, 5.4), ('s', (fx - 2, fy, fx + 9, fy + 0.5), 3.4)]
        upper = -0.65 * s                                  # arms swing against the legs
        a, b = _limb(*shoulder, upper, 15, upper + 0.35 + 0.4 * max(0.0, s), 14)
        store += [('s', a, 4.8), ('s', b, 4.2)]
    return far, body, near


def _inside(parts, x, y):
    for part in parts:
        if part[0] == 'c':
            if math.hypot(x - part[1], y - part[2]) <= part[3]:
                return True
        elif _seg(x, y, *part[1]) <= part[2]:
            return True
    return False


def figure_frame(phase, rows):
    """Grid rows x cols of 0 empty, 1 far limb, 2 body, 3 near limb; edges negative."""
    unit = FIG_H_UNITS / rows
    cols = int(round(FIG_W_UNITS / unit * 2))  # a terminal cell is about half as wide as tall
    layers = _pose(phase)
    grid = [[0] * cols for _ in range(rows)]
    for value, parts in enumerate(layers, 1):
        for r in range(rows):
            y = (r + 0.5) * unit
            row = grid[r]
            for c in range(cols):
                if _inside(parts, (c + 0.5) * unit / 2, y):
                    row[c] = value
    out = []
    for r in range(rows):
        line = []
        for c in range(cols):
            v = grid[r][c]
            if v:
                for rr, cc in ((r + 1, c), (r - 1, c), (r, c + 1), (r, c - 1)):
                    n = grid[rr][cc] if 0 <= rr < rows and 0 <= cc < cols else 0
                    if n < v:
                        v = -v  # outline: drawn brighter
                        break
            line.append(v)
        out.append(line)
    return out


class Figure:
    """All walk frames for one height, built in the drawing thread."""

    def __init__(self, rows):
        self.rows = rows
        self.frames = [None] * CYCLE  # built on first use: the screen appears at once
        self.cols = int(round(FIG_W_UNITS / (FIG_H_UNITS / rows) * 2))

    @staticmethod
    def width_for(rows):
        return int(round(FIG_W_UNITS / (FIG_H_UNITS / rows) * 2))

    def lines(self, tick, left):
        index = tick % CYCLE
        if self.frames[index] is None:
            self.frames[index] = figure_frame(2 * math.pi * index / CYCLE, self.rows)
        frame = self.frames[index]
        n = len(CODE)
        out = []
        for r, row in enumerate(frame):
            parts, colour = [], None
            for c, v in enumerate(row):
                if not v:
                    ch, want = " ", None
                else:
                    # code flows down through the body, like a terminal stream
                    ch = CODE[(c * 7 + r * 3 - tick * 2) % n]
                    want = FAR if abs(v) == 1 else (EDGE if v < 0 else BODY)
                if want and want != colour:
                    parts.append(want)
                    colour = want
                parts.append(ch)
            out.append(" " * left + "".join(parts).rstrip() + RESET)
        return out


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
    """Return (text, critical) for the screen, or None to keep it file-only."""
    critical = record.levelno >= logging.ERROR
    try:
        message = record.getMessage()
    except Exception:
        message = str(record.msg)
    first = message.strip().splitlines()[0] if message.strip() else ""
    if getattr(record, "tui", False):
        return tidy(first), critical
    for pattern, replacement in MILESTONES:
        match = pattern.search(first)
        if match:
            return tidy(match.expand(replacement)), critical
    if critical:
        if record.exc_info and record.exc_info[1] is not None:
            first = f"{first} · {type(record.exc_info[1]).__name__}"
        return tidy(first), True
    return None


# --------------------------------------------------------------------------
# Console
# --------------------------------------------------------------------------
class Console:
    def __init__(self, log_dir=None, fps=None, stream=None):
        enabled = os.environ.get("BEHANC_CONSOLE", "1").strip().lower() not in ("0", "off", "false", "no")
        out = stream or sys.__stdout__
        try:
            self.tty = enabled and out.isatty() and os.environ.get("TERM", "dumb") != "dumb"
        except (AttributeError, ValueError):
            self.tty = False
        self.out = out
        self.log_dir = log_dir
        if fps is None:
            try:
                fps = float(os.environ.get("BEHANC_CONSOLE_FPS", "10"))
            except ValueError:
                fps = 10.0
        self.fps = max(2.0, min(float(fps), 20.0))
        self.lines = collections.deque(maxlen=HISTORY)
        self.lock = threading.Lock()
        self.version = 0
        self.phase = "iniciando"
        self.extra = {}
        self.errors = 0
        self.started = time.monotonic()
        self.stop_event = threading.Event()
        self.thread = None
        self._fd = None
        self._saved_fds = None
        self._termios = None
        self._rss = 0
        self._rss_at = 0.0

    # ---- feeding ---------------------------------------------------------
    def push(self, text: str, critical: bool = False) -> None:
        if not text:
            return
        stamp = time.strftime("%H:%M:%S")
        with self.lock:
            last = self.lines[-1] if self.lines else None
            if last and last[1] == text and last[2] == critical:
                self.lines[-1] = (stamp, text, critical, last[3] + 1)
            else:
                self.lines.append((stamp, text, critical, 1))
            if critical:
                self.errors += 1
            self.version += 1
        if not self.tty:
            mark = "✕" if critical else "›"
            try:
                print(f"{stamp}  {mark}  {text}", file=self.out, flush=True)
            except (OSError, ValueError):
                pass

    def set_phase(self, phase: str) -> None:
        self.phase = phase

    def set(self, key: str, value) -> None:
        """Extra status field shown on the status line, e.g. set('voz', 'na call')."""
        if value is None:
            self.extra.pop(key, None)
        else:
            self.extra[key] = str(value)

    # ---- terminal ownership --------------------------------------------
    def _take_terminal(self):
        tty_fd = self.out.fileno()
        self._fd = os.dup(tty_fd)
        # Keep everything else off the screen: it goes to logs/terminal.log.
        if self.log_dir is not None:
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
        # Typed keys must not echo over the drawing; Ctrl+C keeps working.
        try:
            import termios
            if os.isatty(0):
                self._termios = termios.tcgetattr(0)
                quiet = termios.tcgetattr(0)
                quiet[3] &= ~(termios.ECHO | termios.ICANON)
                termios.tcsetattr(0, termios.TCSANOW, quiet)
        except Exception:
            self._termios = None

    def _give_back_terminal(self):
        if self._termios is not None:
            try:
                import termios
                termios.tcsetattr(0, termios.TCSANOW, self._termios)
            except Exception:
                pass
            self._termios = None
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

    def _write(self, data: str) -> bool:
        raw = data.encode("utf-8", "replace")
        try:
            while raw:
                done = os.write(self._fd, raw)
                raw = raw[done:]
            return True
        except (OSError, TypeError):
            return False

    def _size(self):
        try:
            size = os.get_terminal_size(self._fd)
            return max(20, size.columns), max(6, size.lines)
        except OSError:
            return 80, 24

    # ---- layout ------------------------------------------------------------
    def _memory_mb(self):
        now = time.monotonic()
        if now - self._rss_at > 2:
            self._rss_at = now
            try:
                with open("/proc/self/statm") as fh:
                    pages = int(fh.read().split()[1])
                self._rss = pages * os.sysconf("SC_PAGE_SIZE") / 1048576
            except (OSError, ValueError, IndexError):
                pass
        return self._rss

    @staticmethod
    def _uptime(seconds):
        seconds = int(seconds)
        if seconds < 60:
            return f"{seconds}s"
        minutes, seconds = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes}m {seconds:02d}s"
        hours, minutes = divmod(minutes, 60)
        if hours < 24:
            return f"{hours}h {minutes:02d}m"
        days, hours = divmod(hours, 24)
        return f"{days}d {hours}h"

    def _status(self, cols):
        parts = [self.phase, self._uptime(time.monotonic() - self.started)]
        mem = self._memory_mb()
        if mem:
            parts.append(f"{mem:.0f} MB")
        parts.extend(f"{k} {v}" for k, v in list(self.extra.items()))
        if self.errors:
            parts.append(f"{self.errors} erro" + ("s" if self.errors > 1 else ""))
        return fit("   ·   ".join(parts), cols)

    @staticmethod
    def _fit(text, cols):
        return fit(text, cols)

    def _plan(self, cols, rows):
        """Rows for each block: figure, title, status, then the log fills the rest."""
        overhead = 5  # top margin, gap under the figure, title, status, gap
        fig = min(40, max(16, int(rows * 0.58)), rows - overhead - MIN_LOG_LINES)
        while fig >= 16 and Figure.width_for(fig) > cols - 2:
            fig -= 1  # shrink as a whole; never squeeze one axis
        if fig < 16:
            # Too small for the figure: hide it rather than deform it.
            return {'fig': 0, 'fig_top': 0, 'title': 1, 'status': 2, 'log_top': 4,
                    'log_count': max(1, rows - 3)}
        return {'fig': fig, 'fig_top': 2, 'title': fig + 3, 'status': fig + 4,
                'log_top': fig + 6, 'log_count': rows - fig - overhead}

    # ---- drawing -----------------------------------------------------------
    def _draw_logs(self, cols, top, count):
        with self.lock:
            visible = list(self.lines)[-count:]
        width = max(10, cols - 4)
        buf = []
        # Fill from the top; once full, the oldest line leaves at the top.
        for i in range(count):
            buf.append(f"{ESC}{top + i};1H{CLEAR_LINE}")
            if i >= len(visible):
                continue
            stamp, text, critical, n = visible[i]
            tail = f"  ×{n}" if n > 1 else ""
            body = fit(f"{text}{tail}", width - 14)
            if critical:
                buf.append(f"  {GREY}{stamp}{RESET}  {RED}✕  {body}{RESET}")
            else:
                buf.append(f"  {GREY}{stamp}{RESET}  {WHITE}›  {body}{RESET}")
        return "".join(buf)

    def _loop(self):
        period = 1.0 / self.fps
        tick = 0
        layout = None
        figure = None
        seen_version = -1
        next_full = 0.0
        last_status = ""
        deadline = time.monotonic()
        while not self.stop_event.is_set():
            now = time.monotonic()
            cols, rows = self._size()
            plan = self._plan(cols, rows)
            buf = []
            full = (cols, rows, plan['fig']) != layout or now >= next_full
            if full:
                # Full repaint on resize, and every few seconds to heal any
                # stray write that slipped past the redirect.
                if layout is None or (cols, rows, plan['fig']) != layout:
                    figure = Figure(plan['fig']) if plan['fig'] else None
                layout = (cols, rows, plan['fig'])
                buf.append(CLEAR_ALL)
                seen_version = -1
                last_status = ""
                next_full = now + 5.0
                title = "b e h a n c"
                buf.append(f"{ESC}{plan['title']};{max(1, (cols - len(title)) // 2 + 1)}H{EDGE}{title}{RESET}")
            if figure is not None:
                left = max(0, (cols - figure.cols) // 2)
                for i, line in enumerate(figure.lines(tick, left)):
                    buf.append(f"{ESC}{plan['fig_top'] + i};1H{CLEAR_LINE}{line}")
            status = self._status(cols - 2)
            if status != last_status:
                col = max(1, (cols - width(status)) // 2 + 1)
                buf.append(f"{ESC}{plan['status']};1H{CLEAR_LINE}{ESC}{plan['status']};{col}H{GREY}{status}{RESET}")
                last_status = status
            if self.version != seen_version:
                seen_version = self.version
                buf.append(self._draw_logs(cols, plan['log_top'], plan['log_count']))
            if buf and not self._write("".join(buf)):
                return  # terminal is gone; the bot keeps running
            tick += 1
            deadline += period
            delay = deadline - time.monotonic()
            if delay < 0:  # device slept or lagged: resync instead of bursting
                deadline, delay = time.monotonic(), 0
            self.stop_event.wait(delay)

    # ---- lifecycle -----------------------------------------------------------
    def start(self) -> "Console":
        if not self.tty or self.thread is not None:
            return self
        try:
            self._take_terminal()
        except (OSError, AttributeError, ValueError):
            self.tty = False
            return self
        self._write(ALT_ON + WRAP_OFF + HIDE + CLEAR_ALL)
        self.thread = threading.Thread(target=self._loop, name="behanc-console", daemon=True)
        self.thread.start()
        atexit.register(self.stop)
        return self

    def stop(self) -> None:
        if self.thread is None:
            return
        self.stop_event.set()
        self.thread.join(timeout=2)
        self.thread = None
        self._write(RESET + WRAP_ON + SHOW + ALT_OFF)
        with self.lock:
            tail = list(self.lines)[-8:]
        lines = []
        for stamp, text, critical, n in tail:
            tail_count = f"  ×{n}" if n > 1 else ""
            lines.append(f"{RED if critical else WHITE}{stamp}  {'✕' if critical else '›'}  {text}{tail_count}{RESET}\n")
        self._write("".join(lines))
        try:
            os.close(self._fd)
        except (OSError, TypeError):
            pass
        self._fd = None
        self._give_back_terminal()
        self.tty = False  # anything logged after this prints as plain lines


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


def install(root_logger=None, log_dir=None) -> Console:
    """Replace terminal StreamHandlers with the console. File handlers stay."""
    global _console
    root = root_logger or logging.getLogger()
    for handler in list(root.handlers):
        if type(handler) is logging.StreamHandler:
            root.removeHandler(handler)
    _console = Console(log_dir=log_dir)
    root.addHandler(ConsoleHandler(_console))
    return _console.start()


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
    """Log a line that also shows on screen in white."""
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
            time.sleep(0.7)
        con.set_phase("online")
        demo.error("Falha ao entrar na call · RPC timeout")
        n = 0
        while True:
            n += 1
            milestone(demo, "/play · pedido %d", n)
            time.sleep(1.5)
    except KeyboardInterrupt:
        pass
    finally:
        con.stop()
