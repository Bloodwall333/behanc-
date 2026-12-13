"""Behanc console: a giant red eye made of characters, the live log assembling
in white under it and fading out.

Designed for Termux / Ubuntu (PRoot) on a tablet, standard library only.

* One daemon thread draws at a fixed rate. It never touches the asyncio loop,
  so a stalled loop cannot freeze the screen and the bot never waits on it.
* The whole terminal is the scene: a dark red field of code characters, an eye
  that looks around and blinks, red drips falling from under it. Colours are
  measured glyph by glyph from the reference video. The eye keeps its
  proportions at any size: it shrinks as a whole, never squeezed.
* Only cells that changed since the last frame are written: a few KB a frame,
  so the drawing thread stays light on the tablet's CPU and the GIL.
* Log lines decode in white at random places around the eye, stay a while and
  fade back into the field. Errors are red and stay longer.
* Anything else that prints to the terminal (warnings, child processes, crash
  dumps) is redirected to logs/terminal.log so it cannot tear the layout.
"""
from __future__ import annotations

import atexit
import collections
import logging
import math
import os
import random
import re
import sys
import threading
import time
import unicodedata

ESC = "\x1b["
WHITE = ESC + "97m"
RED = ESC + "1;91m"
GREY = ESC + "90m"
RESET = ESC + "0m"
HIDE, SHOW = ESC + "?25l", ESC + "?25h"
SYNC_ON, SYNC_OFF = ESC + "?2026h", ESC + "?2026l"   # synchronized output: no half-drawn frames
THEME_BLACK, THEME_BACK = "\x1b]11;#000000\x07", "\x1b]111\x07"   # Termux theme background: black while we draw
ALT_ON, ALT_OFF = ESC + "?1049h", ESC + "?1049l"
BLACK_BG = ESC + "1;48;2;0;0;0m"  # the video's black whatever the Termux theme is; bold, like its heavy glyphs
CLEAR_ALL = ESC + "0m" + BLACK_BG + ESC + "2J" + ESC + "3J" + ESC + "H"
WRAP_OFF, WRAP_ON = ESC + "?7l", ESC + "?7h"

HISTORY = 400
LIFE = 14.0          # seconds a normal line stays bright
LIFE_ERROR = 45.0    # errors stay longer
FADE = 2.5           # seconds to sink back into the field
REVEAL = 90.0        # characters decoded per second


# --------------------------------------------------------------------------
# Palette: truecolor (Termux renders it), measured from the reference video
# glyph by glyph. Index 0 is "nothing": a blank cell.
# --------------------------------------------------------------------------
def _rgb(hexcode):
    r, g, b = (int(hexcode[i:i + 2], 16) for i in (1, 3, 5))
    return f"{ESC}38;2;{r};{g};{b}m"


PALETTE = [ESC + "38;2;0;0;0m"]   # 0: an empty black cell (pupil, padding); never resets the black background


def _block(*hexcodes):
    start = len(PALETTE)
    PALETTE.extend(_rgb(h) for h in hexcodes)
    return start, len(hexcodes)


# The field: video percentiles 5 / 25 / 50 / 75 / 90 / 95 / 99, compensated for
# Termux glyphs covering less of a cell than the video's.
_FIELD_HEX = ("#460a10", "#620c14", "#7e0f18", "#8c111b", "#b0141f", "#c81622", "#f01a28")


def _dim(hexcode, f):
    return "#" + "".join(f"{round(int(hexcode[i:i + 2], 16) * f):02x}" for i in (1, 3, 5))


BG0, BGN = _block(*_FIELD_HEX)
DRIP0, DRIPN = _block("#3a0a14", "#5a0c1c", "#7a0f24", "#8d0d26", "#a2142c")
# Iris, rim to pupil (the video's iris is brightest next to the pupil).
IRIS0, IRISN = _block("#881418", "#9b1d21", "#ae1f1f", "#bf2a2a", "#d53530", "#e83e34", "#ff4836")
EMBER = len(PALETTE); PALETTE.append(_rgb("#c8844c"))          # the orange sparks next to the pupil
PUPIL_EDGE = len(PALETTE); PALETTE.append(_rgb("#2e0b0a"))
SCL0, SCLN = _block("#695453", "#745d5d", "#886d6d", "#a08384", "#b39c9b", "#c8b3b2", "#dac5c4")
SHINE = SCL0 + SCLN - 1
TXT0, TXTN = _block("#270c11", "#4b1119", "#6e3a3e", "#977a7c", "#c2b8b8", "#e4dedc", "#f6f4f4")
STAMP0, STAMPN = _block("#1d090f", "#2c0e12", "#44191d", "#5c2c2f", "#764446", "#8e5c5c", "#a07272")
ERR0, ERRN = _block("#270c11", "#4b1119", "#731622", "#8d0d26", "#b01830", "#d82a3c", "#ff4652")
SCRAMBLE = DRIP0 + DRIPN - 1                                     # glyphs still decoding

# The video's field is thin code symbols, with a dense glyph here and there.
FIELD = "()[]{}<>/\\|;:=~+-*!1il,." * 3 + "0@&$"
SCLERA_CH = "&W8B$M@#%MWB&$8"
# The iris in the video: dense glyphs at the pupil, thinner ones out to a fine rim.
IRIS_CH = ("08BW@&$%S3", "ZSC30715t", "il1t7:!;i")
CODE = "01{}[]()<>;:=+-*/#$%&@xFdefasyncawaitreturnimportclassself"

ASPECT = 2.0          # a terminal cell is about twice as tall as it is wide
EYE_RATIO = 0.15      # half-height in rows per column of eye width (the eye is 0.6 as tall as wide)
IRIS = 0.175          # iris radius per column of eye width
PUPIL = 0.29          # pupil radius per iris radius (measured: 27 px of 95)
MIN_EYE_W = 28


class Eye:
    """The scene for one terminal size. frame(t, tick) returns (chars, colours)."""

    def __init__(self, cols, rows, seed=812):
        self.cols, self.rows = cols, rows
        self.rng = rng = random.Random(seed)
        self.layout = lay = self.plan(cols, rows)
        n = cols * rows
        cy = lay['eye_cy'] if lay['eye_w'] else rows / 2
        hh = lay['eye_hh'] or rows / 6
        # The field is lit around the eye's band and sinks into black away from it.
        # Light, measured in the video: the field glows from the eye's outline and
        # fades with distance from it (red 115 at the outline, 60 three rows out,
        # 30 fifteen rows out). It varies in short runs of 1 to 4 cells: same
        # look, a third of the colour codes.
        red = [int(h[1:3], 16) for h in _FIELD_HEX]
        half_w = (lay['eye_w'] or cols * 0.6) / 2
        self.base_lv = []
        for r in range(rows):
            run, jitter = 0, 0.0
            for c in range(cols):
                if run == 0:
                    run, jitter = rng.randint(1, 4), rng.gauss(0, 0.9) + (3 if rng.random() < 0.015 else 0)
                run -= 1
                q = math.hypot((c + 0.5 - cols / 2) / half_w, (r - cy) / hh)
                out = max(0.0, q - 1.0) * hh                 # rows away from the eye's outline
                target = 24 + 56 * math.exp(-out / 2) + 45 * math.exp(-out / 8)
                level = min(range(BGN), key=lambda k: abs(red[k] - target))
                self.base_lv.append(max(0, min(BGN - 1, int(round(level + jitter)))))
        self.bg_ch = [rng.choice(FIELD) for _ in range(n)]
        self.bg_lv = self.base_lv[:]
        self.cells = []
        self.drips = []
        w = lay['eye_w']
        if w:
            left = (cols - w) // 2
            for r in range(lay['eye_cy'] - lay['eye_hh'] - 1, lay['eye_cy'] + lay['eye_hh'] + 2):
                for c in range(left, left + w):
                    u = (c + 0.5 - cols / 2) / (w / 2)
                    if abs(u) < 1 and 0 <= r < rows:
                        base = lay['eye_hh'] * (1 - u * u) ** 0.8          # the lid's reach at this column
                        av = abs(r - lay['eye_cy'])
                        self.cells.append([r * cols + c, c, r, u, base, av,
                                           SCLERA_CH[((c * 2654435761) ^ (r * 40503)) % len(SCLERA_CH)],
                                           self._sclera(c, u, base, av, w, cols)])
            for _ in range(max(3, w // 14)):
                self.drips.append(self._new_drip(first=True))
        # Gaze, blink and pupil follow their own clocks.
        self.gaze = self.target = self.move_from = (0.0, 0.0)
        self.move_at = 0.0
        self.next_move = 1.2
        self.next_blink = 2.5 + rng.random() * 2

    @staticmethod
    def plan(cols, rows):
        """Eye size and place: centred, as wide as the screen allows, never squeezed."""
        w = int(min(cols * 0.94, (rows * 0.36) / EYE_RATIO))   # lying tablet: the height decides
        if w < MIN_EYE_W or rows < 14:
            return {'eye_w': 0, 'eye_hh': 0, 'eye_cy': 0, 'title': rows}
        hh = max(3, round(w * EYE_RATIO))
        return {'eye_w': w, 'eye_hh': hh, 'eye_cy': (rows - 1) // 2, 'title': rows}

    def _new_drip(self, first=False):
        rng, lay = self.rng, self.layout
        w = lay['eye_w']
        c = (self.cols - w) // 2 + int(w * (0.15 + 0.7 * rng.random()))
        top = lay['eye_cy'] + int(lay['eye_hh'] * 0.7)
        y = top + (rng.random() * (self.rows - top) if first else 0)
        return [c, top, y, 3.0 + rng.random() * 7.0, 3 + rng.randrange(8)]  # col, origin, head, speed, length

    def _gaze(self, t):
        rng = self.rng
        if t >= self.next_move:
            self.move_from, self.move_at = self.gaze, t
            # Measured in the video: holds 1 to 2.6 s, often back to the centre, ±13 % of the width.
            self.target = (rng.uniform(-0.6, 0.6), rng.uniform(-0.25, 0.45)) if rng.random() < 0.65 else (0.0, 0.0)
            self.next_move = t + 1.0 + rng.random() * 1.6
        k = min(1.0, (t - self.move_at) / 0.2)           # saccade: fast, then still
        k = 1 - (1 - k) ** 3
        self.gaze = tuple(a + (b - a) * k for a, b in zip(self.move_from, self.target))
        return self.gaze

    def _open(self, t):
        if t >= self.next_blink + 0.26:
            self.next_blink = t + 3.4 + self.rng.random() * 1.6   # the video blinks every 3.6 to 4.9 s
        if t < self.next_blink:
            return 1.0
        return 1.0 - 0.93 * math.sin(math.pi * (t - self.next_blink) / 0.26)

    def frame(self, t, tick):
        rng, cols, rows = self.rng, self.cols, self.rows
        ch, lv = self.bg_ch, self.bg_lv
        # The field shimmers: a few cells change character and light every frame.
        for _ in range(max(4, min(48, cols * rows // 90))):   # a fixed few: big screens stay light
            i = rng.randrange(cols * rows)
            ch[i] = rng.choice(FIELD)
            if rng.random() < 0.25:
                lv[i] = max(0, min(BGN - 1, self.base_lv[i] + rng.choice((-1, 1))))
            else:
                lv[i] = self.base_lv[i]
        chars = ch[:]
        # The field stays still (the video's faint pulse repainted the whole screen
        # several times a second, and Termux showed those frames half drawn).
        colours = [BG0 + v for v in lv]
        for d in self.drips:
            col, origin, head, speed, length = d
            d[2] = head = head + speed / 10.0
            if head - length > rows:
                d[:] = self._new_drip()
                continue
            for k in range(length + 1):
                r = int(head) - k
                if origin <= r < rows:
                    i = r * cols + col
                    colours[i] = DRIP0 + max(0, DRIPN - 1 - (k * DRIPN) // (length + 1))
                    chars[i] = "|" if k else rng.choice("$&8B%")
        if self.cells:
            self._eye(t, tick, chars, colours)
        return chars, colours

    @staticmethod
    def _sclera(c, u, lid, av, w, cols):
        """White of the eye: lit near the centre, darker toward the corners and lids."""
        edge = min(1.0, (lid - av) / max(1.0, lid * 0.45))
        near = max(0.0, 1.0 - abs(c + 0.5 - cols / 2) / (w * 0.42))
        light = (0.4 + 0.6 * edge) * (0.6 + 0.4 * near) * (1 - 0.45 * abs(u) ** 3)
        return SCL0 + max(0, min(SCLN - 1, int(light * SCLN)))

    def _eye(self, t, tick, chars, colours):
        lay, cols = self.layout, self.cols
        w, hh, cy = lay['eye_w'], lay['eye_hh'], lay['eye_cy']
        opening = self._open(t)
        gx, gy = self._gaze(t)
        ix = cols / 2 + gx * w * 0.2
        iy = cy + gy * hh * 0.35
        r_iris = w * IRIS
        r_pupil = PUPIL + 0.03 * math.sin(t * 1.3)       # the pupil breathes
        shine_x, shine_y = ix - r_iris * 0.33, iy - r_iris * 0.33 / ASPECT
        reach = r_iris + 1.5                               # only cells this close can be iris or pupil
        for i, c, r, u, base, av, sclera_ch, sclera_col in self.cells:
            lid = base * opening
            if av > lid + 0.15:
                if opening < 1.0 and av <= base + 0.15:
                    colours[i] = BG0 + 1                   # under a closing lid: one dark colour, cheap to draw
                continue
            dx = c + 0.5 - ix
            if -reach < dx < reach:
                dy = (r + 0.5 - iy) * ASPECT
                d = math.hypot(dx, dy) / r_iris
                if d < r_pupil:
                    chars[i], colours[i] = " ", 0
                    continue
                if d < 1.0:
                    k = (d - r_pupil) / (1.0 - r_pupil)      # 0 at the pupil, 1 at the rim
                    if abs(c + 0.5 - shine_x) < 1.6 and abs(r + 0.5 - shine_y) < 0.6:
                        chars[i], colours[i] = "@", SHINE
                        continue
                    # Each iris glyph changes every 16 frames, staggered: a sixteenth of them per frame.
                    phase = ((c * 7 + r * 13) & 15)
                    noise = ((c * 73856093) ^ (r * 19349663) ^ (((tick + phase) >> 4) * 83492791)) & 0xFFFF
                    glyphs = IRIS_CH[0 if k < 0.35 else 1 if k < 0.65 else 2]
                    chars[i] = glyphs[noise % len(glyphs)]
                    if k < 0.07:
                        colours[i] = PUPIL_EDGE
                    else:
                        # Smooth rings (long runs of one colour), a darker or lighter glyph now and then.
                        band = int((1 - k) * (IRISN - 1) + 0.5) + (noise % 8 == 0) - (noise % 8 == 1)
                        colours[i] = EMBER if k < 0.35 and noise % 11 == 0 else IRIS0 + max(0, min(IRISN - 1, band))
                    continue
                if d < 1.07:
                    chars[i], colours[i] = " ", 0          # the dark ring between iris and white
                    continue
            chars[i] = sclera_ch
            # Lit around the eye's centre, not the iris: a glance only repaints the iris.
            colours[i] = sclera_col if opening == 1.0 else self._sclera(c, u, lid, av, w, cols)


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
        self._glyphs = random.Random(7)
        self._spots = {}
        self._spots_for = None
        self._gone = set()
        self._failed = False

    # ---- feeding ---------------------------------------------------------
    def push(self, text: str, critical: bool = False) -> None:
        if not text:
            return
        stamp = time.strftime("%H:%M:%S")
        now = time.monotonic()
        with self.lock:
            last = self.lines[-1] if self.lines else None
            if last and last[1] == text and last[2] == critical:
                # Same line again: count it and keep it lit, without decoding again.
                self.lines[-1] = (stamp, text, critical, last[3] + 1, now - 5.0)
            else:
                self.lines.append((stamp, text, critical, 1, now))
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
        self.phase = phase  # kept for callers; the screen shows only the eye and the log

    def set(self, key: str, value) -> None:
        """Extra status field, kept for callers; not drawn."""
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
        """Write everything. A non-blocking terminal (shared with some other
        program) makes us wait, never drop half a frame."""
        raw = data.encode("utf-8", "replace")
        while raw:
            try:
                done = os.write(self._fd, raw)
            except (BlockingIOError, InterruptedError):
                import select
                select.select([], [self._fd], [], 0.5)
                if self.stop_event.is_set():
                    return False
                continue
            except (OSError, TypeError):
                return False
            raw = raw[done:]
        return True

    def _size(self):
        try:
            size = os.get_terminal_size(self._fd)
            return max(20, size.columns), max(6, size.lines)
        except OSError:
            return 80, 24

    def _plan(self, cols, rows):
        return Eye.plan(cols, rows)

    # ---- text on the scene -------------------------------------------------
    @staticmethod
    def _cells(text):
        """Characters with their column width; wide ones take a second, empty cell."""
        out = []
        for ch in text:
            if unicodedata.combining(ch):
                continue
            out.append(ch)
            if unicodedata.east_asian_width(ch) in ("W", "F"):
                out.append(None)
        return out

    @staticmethod
    def _put(chars, colours, cols, row, start, cells, paint):
        """Write cells on one row with a blank cell each side, so text reads on the field."""
        base = (row - 1) * cols
        for k in range(-1, len(cells) + 1):
            c = start + k
            if not 0 <= c < cols:
                continue
            if k < 0 or k >= len(cells) or cells[k] == " ":
                chars[base + c], colours[base + c] = " ", 0
            elif cells[k] is None:
                chars[base + c], colours[base + c] = "", 0      # second half of a wide character
            else:
                chars[base + c], colours[base + c] = cells[k], paint(k)

    def _visible(self, now, count):
        with self.lock:
            recent = list(self.lines)[-count:]
        alive = []
        for stamp, text, critical, n, born in recent:
            age = now - born
            if age < (LIFE_ERROR if critical else LIFE) + FADE:
                alive.append((stamp, text, critical, n, age, born))
        return alive

    def _spot(self, born, length, plan, cols, rows, taken):
        """A random free row away from the eye, and a random column where the line fits."""
        spot = self._spots.get(born)
        if spot:
            return spot
        rng = self._glyphs
        eye_top = plan['eye_cy'] - plan['eye_hh'] if plan['eye_w'] else -9
        eye_bottom = plan['eye_cy'] + plan['eye_hh'] + 2 if plan['eye_w'] else -9
        free = [r for r in range(1, plan['title'] - 1)
                if not eye_top <= r <= eye_bottom and r not in taken]
        if free:
            row = rng.choice(free)
        elif not self._spots:
            return None                                  # no row outside the eye at all: tiny screen
        else:
            # Every row is in use: the oldest line leaves now and gives its row up.
            oldest = min(self._spots)
            row = self._spots.pop(oldest)[0]
            self._gone.add(oldest)
        col = 2 + rng.randrange(max(1, cols - length - 3))
        self._spots[born] = (row, col)
        return row, col

    def _draw_text(self, chars, colours, cols, rows, plan, now):
        if self._spots_for != (cols, rows):
            self._spots, self._spots_for, self._gone = {}, (cols, rows), set()
        lines = self._visible(now, rows)
        alive = {line[5] for line in lines}
        for born in [b for b in self._spots if b not in alive]:
            del self._spots[born]
        self._gone &= alive
        lines = [line for line in lines if line[5] not in self._gone]
        rng = self._glyphs
        width_max = max(10, cols - 6)
        taken = [spot[0] for spot in self._spots.values()]
        # Places first, drawing after: a line that gives up its row is never drawn under the new one.
        placed = []
        for stamp, text, critical, n, age, born in lines:
            tail = f"  ×{n}" if n > 1 else ""
            body = fit(f"{text}{tail}", width_max - 14)
            cells = self._cells(f"{stamp}  {'✕' if critical else '›'}  " + body)
            fresh = born not in self._spots
            spot = self._spot(born, len(cells), plan, cols, rows, taken)
            if spot is None:
                continue
            if fresh:
                taken.append(spot[0])
            placed.append((stamp, critical, age, born, cells))
        for stamp, critical, age, born, cells in placed:
            if born in self._gone:
                continue
            row, start = self._spots[born]
            life = LIFE_ERROR if critical else LIFE
            fade = max(0.0, min(1.0, (age - life) / FADE))
            level = int(round((1 - fade) * 6))
            shown = int(age * REVEAL)
            ink0 = ERR0 if critical else TXT0
            stamp_len = len(stamp)

            def paint(k, level=level, shown=shown, ink0=ink0, stamp_len=stamp_len):
                if k >= shown:
                    return SCRAMBLE
                return (STAMP0 if k < stamp_len else ink0) + level

            if shown < len(cells):
                # Decoding: the next characters flicker as code before they settle.
                cells = cells[:shown] + [rng.choice(CODE) if ch not in (" ", None) and k < shown + 6 else
                                         (" " if ch is not None else None)
                                         for k, ch in enumerate(cells[shown:], shown)]
            self._put(chars, colours, cols, row, start, cells, paint)
        title = self._cells("b e h a n c")
        self._put(chars, colours, cols, plan['title'], (cols - len(title)) // 2, title,
                  lambda k: STAMP0 + STAMPN - 1)

    # ---- drawing -----------------------------------------------------------
    @staticmethod
    def _diff(chars, colours, prev_chars, prev_colours, cols, heal=(0, 0)):
        """Escape codes for the cells that changed, one cursor jump per run.

        Cells in the heal range are rewritten even if unchanged: if the terminal
        ever lost what was drawn (resize, app switch, a stray write), the screen
        mends itself a few rows per frame, without a blank flash."""
        heal_from, heal_to = heal[0] * cols, min(len(chars), heal[1] * cols)
        if prev_chars is None:
            todo = range(len(chars))
        else:
            todo = [i for i, (a, b, c, d) in enumerate(zip(chars, colours, prev_chars, prev_colours))
                    if a != c or b != d]
            if heal_to > heal_from:
                todo = sorted(set(todo).union(range(heal_from, heal_to)))
        out = []
        colour = None
        last = -2
        for i in todo:
            ch = chars[i]
            if ch == "":
                last = -2                                    # covered by the wide character before it
                continue
            # A jump at every gap and every row start: wrap is off, nothing may rely on it.
            if i != last + 1 or i % cols == 0:
                out.append(f"{ESC}{i // cols + 1};{i % cols + 1}H")
            last = i
            if PALETTE[colours[i]] != colour:
                colour = PALETTE[colours[i]]
                out.append(colour)
            out.append(ch)
        return "".join(out)

    def _loop(self):
        period = 1.0 / self.fps
        tick = 0
        scene = None
        prev = (None, None)
        heal_row = 0
        t0 = time.monotonic()
        deadline = t0
        while not self.stop_event.is_set():
            now = time.monotonic()
            cols, rows = self._size()
            buf = [SYNC_ON, BLACK_BG]            # one atomic frame where Termux supports it; black re-asserted
            if scene is None or (scene.cols, scene.rows) != (cols, rows):
                scene = Eye(cols, rows)          # resized: one clear, then everything
                buf.append(CLEAR_ALL)
                prev = (None, None)
            step = 1                             # one row per frame is rewritten anyway: a lost screen mends itself
            heal = (heal_row, heal_row + step)
            heal_row = 0 if heal_row + step >= rows else heal_row + step
            try:
                chars, colours = scene.frame(now - t0, tick)
                self._draw_text(chars, colours, cols, rows, scene.layout, now)
                buf.append(self._diff(chars, colours, prev[0], prev[1], cols, heal))
                prev = (chars, colours)
            except Exception:
                # A drawing bug must never freeze the screen: note it once, start the scene over.
                if not self._failed:
                    self._failed = True
                    logging.getLogger("behanc.console").exception("Console: falha ao desenhar, recomeçando a cena")
                scene, prev = None, (None, None)
                self.stop_event.wait(1.0)
                continue
            buf.append(SYNC_OFF)
            if not self._write("".join(buf)):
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
        self._write(ALT_ON + THEME_BLACK + WRAP_OFF + HIDE + CLEAR_ALL)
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
        self._write(RESET + WRAP_ON + SHOW + THEME_BACK + ALT_OFF)
        with self.lock:
            tail = list(self.lines)[-8:]
        lines = []
        for stamp, text, critical, n, _born in tail:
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
            time.sleep(2.5)
    except KeyboardInterrupt:
        pass
    finally:
        con.stop()
