"""Behanc 7: console, text style. Standard library only."""
import io
import logging

from bot import console
from bot.text_style import style


def test_console_prints_one_plain_line_per_event():
    out = io.StringIO()
    c = console.Console(stream=out, color=False)
    c.push("Bot API conectada")
    c.push("Telegram pediu espera", logging.WARNING)
    c.push("falhou", logging.ERROR)
    lines = out.getvalue().splitlines()
    assert [line.split("  ", 2)[1:] for line in lines] == [["info", "Bot API conectada"],
                                                          ["warn", "Telegram pediu espera"],
                                                          ["erro", "falhou"]]
    assert all(len(line.split("  ", 1)[0]) == 8 for line in lines)       # HH:MM:SS
    assert "\x1b" not in out.getvalue() and c.errors == 1


def test_console_colours_only_warnings_and_errors_and_never_moves_the_cursor():
    out = io.StringIO()
    c = console.Console(stream=out, color=True)
    c.banner("7.7")
    for level in (logging.INFO, logging.WARNING, logging.ERROR):
        c.push("x", level)
    text = out.getvalue()
    assert text.startswith(console.BOLD + "behanc 7.7")
    info, warn, err = text.strip().splitlines()[-3:]
    assert console.YELLOW not in info and console.RED not in info
    assert console.YELLOW in warn and console.RED in err
    import re
    assert set(re.findall(r"\x1b\[[0-9;?]*([A-Za-z])", text)) == {"m"}  # colour only: no cursor, no screen switch


def test_console_collapses_repeats_and_keeps_old_api():
    out = io.StringIO()
    c = console.Console(stream=out, color=False)
    for i in range(console.HISTORY + 5):
        c.push(f"linha {i}")
    assert len(c.lines) == console.HISTORY
    out.truncate(0); out.seek(0)
    c.push("igual"); c.push("igual"); c.push("igual"); c.push("outra", True)   # bool = old 'critical'
    assert c.lines[-2][3] == 3
    assert [line.split("  ", 2)[2] for line in out.getvalue().splitlines()] == ["igual", "(repetiu ×3)", "outra"]
    assert c.lines[-1][2] == logging.ERROR
    c.set_phase("online"); c.set("tela", "ao vivo"); c.set("tela", None); c.stop()
    assert not hasattr(console, "Eye")


def test_describe_filters_noise_and_keeps_warnings_and_errors():
    def rec(level, msg, **extra):
        r = logging.LogRecord("x", level, __file__, 1, msg, (), None)
        r.__dict__.update(extra)
        return r
    assert console.describe(rec(logging.INFO, "MUSIC PREFETCH | ready")) is None
    assert console.describe(rec(logging.INFO, "CORE77 | POLLING OK | x")) == ("Polling ativo", logging.INFO)
    assert console.describe(rec(logging.INFO, "Behanc started | @meu_bot | feeds")) == ("Behanc online · @meu_bot", logging.INFO)
    assert console.describe(rec(logging.INFO, "/play · Ana · grupo", tui=True)) == ("/play · Ana · grupo", logging.INFO)
    assert console.describe(rec(logging.WARNING, "lento"))[1] == logging.WARNING
    assert console.describe(rec(logging.ERROR, "falhou geral"))[1] == logging.ERROR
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
