"""Render every card with fake data: valid image, sane size, fast enough."""
import io
import statistics
import time

import pytest
from PIL import Image

from bot.ui import cards, kit


def _avatar(color, size=160):
    buf = io.BytesIO()
    Image.new("RGB", (size, size), color).save(buf, "JPEG")
    return buf.getvalue()


AV = [_avatar((180, 120, 140)), _avatar((90, 60, 120)), None, b"not an image"]
WINDOW = [
    {"rank": 18 + i, "name": n, "value": v, "avatar": AV[i % 4]}
    for i, (n, v) in enumerate([("o", 2756), ("tek*", 2675), ("sedated", 2320), ("abbi", 2272), ("Eternal", 2255)])
]
TOP = [(i + 1, f"member {i + 1}", 9000 - i * 700, AV[i % 4]) for i in range(10)]

CASES = {
    "rank_timeline": lambda: cards.rank_timeline(WINDOW, 2),
    "rank_timeline_edge": lambda: cards.rank_timeline(WINDOW[:2], 0),
    "leaderboard": lambda: cards.leaderboard("top messages", TOP, "this week"),
    "profile": lambda: cards.profile("sedated", AV[0], [("messages", "2320"), ("level", "14"), ("xp", "18.4k")], 20),
    "now_playing": lambda: cards.now_playing("Nightcall", "Kavinsky", AV[1], 83, 258, "tek*"),
    "now_playing_nocover": lambda: cards.now_playing("x" * 120, "", None, 0, 0),
    "info": lambda: cards.info("status", ["all good", ("uptime", "3d 4h"), ("queue", "2")], label="bot"),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_card_renders_fast(name):
    render = CASES[name]
    render()  # warm caches (fonts, masks, background)
    times = []
    for _ in range(3):
        t = time.perf_counter()
        out = render()
        times.append(time.perf_counter() - t)
    assert isinstance(out, bytes) and out[:3] == b"\xff\xd8\xff"
    im = Image.open(io.BytesIO(out))
    assert im.format == "JPEG" and im.width == kit.WIDTH and 300 <= im.height <= 2400
    assert statistics.median(times) < 0.4, f"{name} took {statistics.median(times) * 1000:.0f} ms"


def test_png_output_and_empty_inputs():
    out = cards.info("help", [], fmt="PNG")
    assert out[:8] == b"\x89PNG\r\n\x1a\n"
    assert Image.open(io.BytesIO(out)).width == kit.WIDTH
    assert cards.rank_timeline([], 0)[:2] == b"\xff\xd8"
    assert cards.leaderboard("top", [], "today")[:2] == b"\xff\xd8"


def test_text_helpers():
    f = kit.font("bold", 34)
    s = kit.fit("a very long username that will never fit in here", f, 200)
    assert s.endswith("…") and f.getlength(s) <= 200
    assert kit.fit("short", f, 200) == "short"
    assert kit.initials("lucas ferreira") == "LF" and kit.initials("") == "?"
    assert kit.fmt_count(12500) == "12.5k" and kit.fmt_time(83) == "1:23"
