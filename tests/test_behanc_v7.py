"""Behanc 7: console, text style. Standard library only."""
import io
import logging

from bot import console
from bot.text_style import style


def test_eye_fills_the_screen_and_keeps_its_shape():
    for cols, rows in ((140, 44), (120, 34), (100, 56), (64, 30)):
        eye = console.Eye(cols, rows)
        chars, colours = eye.frame(0.5, 5)
        assert len(chars) == len(colours) == cols * rows
        assert colours.count(0) < cols * rows * 0.05          # the field covers everything but the pupil
        lay = eye.layout
        assert lay['eye_w'] <= cols and abs(lay['eye_hh'] - round(lay['eye_w'] * console.EYE_RATIO)) <= 1
        assert lay['eye_hh'] * 2 + 1 <= rows * 0.75           # room left around it for the log
        centre = lay['eye_cy'] * cols + cols // 2
        assert any(colours[lay['eye_cy'] * cols + c] >= console.SCL0 for c in range(cols))   # the white is drawn
        assert chars[centre] == " " or colours[centre] >= console.IRIS0                    # pupil or iris in the middle
    assert console.Eye(40, 10).layout['eye_w'] == 0          # too small: hidden, never squeezed


def test_eye_blinks_and_looks_around():
    eye = console.Eye(100, 56)
    blink = eye.next_blink
    assert eye._open(0.0) == 1.0
    assert eye._open(blink + 0.13) < 0.2
    first = eye.next_move
    eye._gaze(first + 1)
    assert eye.next_move > first + 1 and eye.move_at == first + 1   # a new saccade was planned


def test_lines_assemble_at_random_places_then_fade_out():
    import time
    c = console.Console(stream=io.StringIO())
    c.push("Polling ativo")
    born = c.lines[-1][4]
    assert c._visible(born + 1, 10)
    assert not c._visible(born + console.LIFE + console.FADE + 0.1, 10)
    c.push("falhou", critical=True)
    assert c._visible(c.lines[-1][4] + console.LIFE + console.FADE + 1, 10)   # errors stay longer
    for i in range(6):
        c.push(f"linha {i}")
    eye = console.Eye(140, 44)
    chars, colours = eye.frame(1.0, 10)
    c._draw_text(chars, colours, 140, 44, eye.layout, time.monotonic() + 1)
    lay = eye.layout
    rows = [r for r, _ in c._spots.values()]
    assert len(set(rows)) == len(rows)                                        # one row each, never stacked
    assert len(rows) + len(c._gone) == 8                                      # full: the oldest gave its row up
    assert all(not lay['eye_cy'] - lay['eye_hh'] <= r <= lay['eye_cy'] + lay['eye_hh'] + 2 for r in rows)
    screen = "".join(ch or "" for ch in chars)
    assert "b e h a n c" in screen and "linha 5" in screen
    out = console.Console._diff(chars, colours, None, None, 140)
    assert out.count("\x1b[") > 10 and console.Console._diff(chars, colours, chars, colours, 140) == ""


def test_lines_scroll_and_repeat_counter():
    c = console.Console(stream=io.StringIO())
    for i in range(console.HISTORY + 5):
        c.push(f"linha {i}")
    assert len(c.lines) == console.HISTORY
    c.push("igual"); c.push("igual")
    assert c.lines[-1][3] == 2


def test_describe_filters_noise_and_keeps_errors():
    def rec(level, msg, **extra):
        r = logging.LogRecord("x", level, __file__, 1, msg, (), None)
        r.__dict__.update(extra)
        return r
    assert console.describe(rec(logging.INFO, "MUSIC PREFETCH | ready")) is None
    assert console.describe(rec(logging.INFO, "CORE77 | POLLING OK | x")) == ("Polling ativo", False)
    assert console.describe(rec(logging.INFO, "Behanc started | @meu_bot | feeds")) == ("Behanc online · @meu_bot", False)
    assert console.describe(rec(logging.ERROR, "falhou geral"))[1] is True
    assert "‹token›" in console.tidy("token 123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")


def test_text_style_keeps_length_and_code():
    for text, mode in (("QUIZ | MATÉRIAS", None), ("<b>SCREEN | LIVE</b>\n<code>A | B</code>", "HTML"),
                       ("Fácil: 1 | Médio: 2", "HTML"), ("KKKK QUE ISSO", None)):
        assert len(style(text, mode)) == len(text)
    assert style("QUIZ | MATÉRIAS") == "Quiz · matérias"
    assert style("MTPROTO | ID DO GRUPO") == "MTProto · ID do grupo"
    assert "<code>A | B</code>" in style("<b>X | Y</b>\n<code>A | B</code>", "HTML")
    assert style("a | b", "MarkdownV2") == "a | b"
    assert style("KKKK QUE ISSO") == "KKKK QUE ISSO"   # user shouting untouched


def test_decorate_bolds_headers_and_escapes():
    from bot.text_style import decorate
    assert decorate('SCREEN | LIVE\nVideos: 3', None) == ('<b>Screen · live</b>\nVideos: 3', 'HTML')
    text, mode = decorate('Título\n\nA<B & C\nUso: /p', None)
    assert mode == 'HTML' and '&lt;B &amp; C' in text and '<i>Uso: /p</i>' in text
    assert decorate('Claro\nresposta livre', None)[0] == 'Claro\nresposta livre'
    assert decorate('a | b', 'MarkdownV2') == ('a | b', 'MarkdownV2')
    long = 'x <' * 1500
    assert decorate('T | X\n' + long, None)[1] is None   # too long once escaped: stays plain


def _terminal_without_wrap(data, cols, rows, grid=None):
    """A tiny terminal with autowrap off, like Termux under the console: past the
    last column every character lands on that column."""
    import re
    grid = grid or [[" "] * cols for _ in range(rows)]
    r = c = 0
    for m in re.finditer(r"\x1b\[(\d+);(\d+)H|\x1b\[[0-9;]*m|(.)", data, re.S):
        if m.group(1):
            r, c = int(m.group(1)) - 1, int(m.group(2)) - 1
        elif m.group(3) is not None:
            grid[r][min(c, cols - 1)] = m.group(3)
            c += 1
    return grid


def test_frames_land_on_a_terminal_without_autowrap():
    """Regression: a run of cells crossing a row end left every next row undrawn on
    Termux (wrap off), so only changed cells showed: the eye came out in stripes."""
    import time
    cols, rows = 140, 44
    eye = console.Eye(cols, rows)
    c = console.Console(stream=io.StringIO())
    prev = (None, None)
    grid = None
    for tick in range(40):
        chars, colours = eye.frame(tick / 10, tick)
        c._draw_text(chars, colours, cols, rows, eye.layout, time.monotonic())
        grid = _terminal_without_wrap(console.Console._diff(chars, colours, *prev, cols, (0, 2)), cols, rows, grid)
        prev = (chars, colours)
        want = [[(ch or " ") for ch in chars[y * cols:(y + 1) * cols]] for y in range(rows)]
        assert grid == want, f"frame {tick} differs from what the terminal shows"


def test_frames_stay_small_so_termux_never_shows_half_a_frame():
    """Termux draws whatever bytes it has: big frames show torn (half old, half new)."""
    import time
    for cols, rows, median_kb, worst_kb in ((140, 44, 4, 20), (250, 80, 8, 45)):
        eye = console.Eye(cols, rows)
        c = console.Console(stream=io.StringIO())
        prev, sizes = (None, None), []
        for tick in range(200):
            chars, colours = eye.frame(tick / 10, tick)
            c._draw_text(chars, colours, cols, rows, eye.layout, time.monotonic())
            out = console.Console._diff(chars, colours, *prev, cols, (tick % rows, tick % rows + 1))
            prev = (chars, colours)
            if tick:
                sizes.append(len(out.encode()))
        sizes.sort()
        assert sizes[len(sizes) // 2] < median_kb * 1024 and sizes[-1] < worst_kb * 1024, (cols, rows, sizes[len(sizes) // 2], sizes[-1])
