"""Behanc 7: console, text style. Standard library only."""
import io
import logging

from bot import console
from bot.text_style import style


def test_figure_scales_without_deforming():
    for rows in (16, 27, 40):
        fig = console.Figure(rows)
        lines = fig.lines(0, 0)
        assert len(lines) == rows
        frame = console.figure_frame(0.7, rows)
        assert all(len(r) == fig.cols for r in frame)
        assert any(any(v for v in r) for r in frame[-rows // 4:])   # legs reach the bottom quarter
    # width grows in proportion to height
    assert abs(console.Figure.width_for(40) / 40 - console.Figure.width_for(20) / 20) < 0.1


def test_layout_never_squeezes_the_figure():
    c = console.Console(stream=io.StringIO())
    plan = c._plan(64, 50)
    assert plan['fig'] >= 16 and plan['log_count'] >= console.MIN_LOG_LINES
    assert plan['log_top'] + plan['log_count'] - 1 <= 50
    assert c._plan(30, 12)['fig'] == 0          # too small: hidden, not deformed
    assert console.Figure.width_for(c._plan(40, 60)['fig']) <= 38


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
