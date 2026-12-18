"""Insight cards: /stats, /streak, /recap (also posted on Sundays) and /status.

Plain data in, JPEG bytes out, drawn only with ``kit`` (docs/DESIGN.md).
One series per chart, one hue (the accent) for magnitude, quiet grid.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Mapping, Sequence

from PIL import Image, ImageDraw, ImageFilter

from . import cards as c
from . import kit as k
from .renders import clean, handle, num, _rail_rows

W, M = k.WIDTH, k.MARGIN
PANEL_R = 40
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HEAT_LOW = (40, 18, 23)       # an empty heat cell, just above the panel
LINE_SOFT = (50, 24, 30)


# ------------------------------------------------------------------ helpers


def _delta(now: int, before: int) -> str:
    if not before:
        return "first week on record" if now else ""
    pct = round((now - before) * 100 / before)
    if pct == 0:
        return "same as last week"
    return f"{'+' if pct > 0 else '−'}{abs(pct)}% vs last week"


def _head(img, y: int, kicker: str, name: str, photo=None, sub: str = "", d: int = 124) -> int:
    """Ring avatar + kicker + big name. Returns the y under the block."""
    cx, cy = M + 8 + d // 2, y + d // 2
    k.ring_avatar(img, (cx, cy), d, photo, name)
    tx = cx + d // 2 + 40
    maxw = W - M - tx
    k.kicker(img, (tx, cy - (30 if sub else 18)), kicker)
    nf = k.fit_size(name, "bold", 50, 34, maxw)
    k.draw_text(img, (tx - 2, cy + (26 if sub else 36)), k.fit(name, nf, maxw), nf, k.TEXT)
    if sub:
        sf = k.font("medium", 25)
        k.draw_text(img, (tx, cy + 64), k.fit(sub, sf, maxw), sf, k.TEXT_2)
    return y + d


def _hero_pill(img, box, lab: str, value: str, caption: str = "", right: Sequence[tuple[str, str]] = ()) -> None:
    """The one focused pill of a card: label, hero number, caption; optional stats on the right."""
    x0, y0, x1, y1 = box
    k.focus_pill(img, box, radius=60, lift=12)
    k.label(img, (x0 + 60, y0 + 58), lab, size=17, fill=(206, 198, 201))
    k.hero(img, (x0 + 54, y0 + 150), value, 88)
    if caption:
        k.draw_text(img, (x0 + 60, y0 + 196), caption, k.font("medium", 25), (214, 160, 172))
    rx = x1 - 60
    ry = y0 + 58
    for lab2, val in right:
        k.label(img, (rx, ry), lab2, size=16, fill=(206, 198, 201), anchor="rs")
        k.draw_text(img, (rx, ry + 46), val, k.font("semibold", 34), k.TEXT, anchor="rs")
        ry += 92


def _panel(img, box, lab: str, note: str = "") -> None:
    x0, y0, x1, _ = box
    k.pill(img, box, radius=PANEL_R)
    k.label(img, (x0 + 40, y0 + 52), lab, size=16)
    if note:
        k.draw_text(img, (x1 - 40, y0 + 52), note, k.font("medium", 22), k.TEXT_2, anchor="rs")


@lru_cache(maxsize=8)
def _vfade(w: int, h: int, top: float, bottom: float) -> Image.Image:
    strip = Image.new("L", (1, h))
    strip.putdata([int(255 * (top + (bottom - top) * y / max(1, h - 1))) for y in range(h)])
    return strip.resize((w, h), Image.NEAREST)


def _sparkline(img, box, values: Sequence[float], labels: tuple[str, str] = ("", "")) -> None:
    """Area chart of one series: accent line with glow, fill fading to nothing, last point marked."""
    x0, y0, x1, y1 = (int(v) for v in box)
    w, h = x1 - x0, y1 - y0
    vals = [max(0.0, float(v or 0)) for v in values] or [0.0]
    top = max(vals) or 1.0
    n = len(vals)
    pts = [(x0 + (w * i / max(1, n - 1)), y1 - (h * v / top)) for i, v in enumerate(vals)]
    # quiet baseline + midline
    k.line(img, (x0, y1, x1, y1), LINE_SOFT, 1)
    for gy in (y0, (y0 + y1) // 2):
        for gx in range(x0, x1, 14):
            k.line(img, (gx, gy, min(x1, gx + 5), gy), (44, 20, 26), 1)
    # area (4x supersampled polygon mask, gradient alpha)
    S = 4
    big = Image.new("L", (w * S, (h + 4) * S), 0)
    poly = [((px - x0) * S, (py - y0) * S) for px, py in pts] + [((x1 - x0) * S, h * S), (0, h * S)]
    ImageDraw.Draw(big).polygon(poly, fill=255)
    area = big.resize((w, h + 4), Image.BOX)
    from PIL import ImageChops
    area = ImageChops.multiply(area, _vfade(w, h + 4, 0.42, 0.0))
    img.paste(k.ACCENT, (x0, y0), area)
    # line: glow then the stroke, both supersampled
    big = Image.new("L", ((w + 40) * S, (h + 40) * S), 0)
    ImageDraw.Draw(big).line([((px - x0 + 20) * S, (py - y0 + 20) * S) for px, py in pts],
                             fill=255, width=3 * S, joint="curve")
    stroke = big.resize((w + 40, h + 40), Image.BOX)
    halo = stroke.resize(((w + 40) // 4, (h + 40) // 4), Image.BILINEAR).filter(ImageFilter.GaussianBlur(2.5))
    halo = halo.resize(stroke.size, Image.BILINEAR).point(lambda v: min(255, v * 2))
    img.paste(k.ACCENT, (x0 - 20, y0 - 20), k.scale_mask(halo, 0.55))
    img.paste((246, 96, 122), (x0 - 20, y0 - 20), stroke)
    # peak + last point
    pi = max(range(n), key=lambda i: vals[i])
    if n > 2 and vals[pi] > 0 and pi != n - 1:
        px, py = pts[pi]
        k.dot(img, (px, py), 14, (12, 2, 5), ring=(246, 96, 122), ring_w=2)
        k.draw_text(img, (px, py - 18), k.fmt_count(int(vals[pi])), k.font("semibold", 21), k.TEXT_2, anchor="ms")
    lx, ly = pts[-1]
    k.glow(img, (lx - 12, ly - 12, lx + 12, ly + 12), opacity=0.7, blur=14)
    k.dot(img, (lx, ly), 24, (250, 236, 240), ring=k.ACCENT, ring_w=4)
    mf = k.font("medium", 21)
    if labels[0]:
        k.draw_text(img, (x0, y1 + 36), labels[0], mf, k.TEXT_3)
    if labels[1]:
        k.draw_text(img, (x1, y1 + 36), labels[1], mf, k.TEXT_3, anchor="rs")


def _heat(t: float):
    """Single-hue sequential: empty cell -> accent, eased so quiet hours stay quiet."""
    t = max(0.0, min(1.0, t)) ** 0.8
    if t < 0.5:
        return k.mix(HEAT_LOW, (118, 30, 50), t / 0.5)
    return k.mix((118, 30, 50), (246, 74, 104), (t - 0.5) / 0.5)


def _heatmap(img, box, grid: Sequence[Sequence[float]]) -> tuple[int, int] | None:
    """7 x 24 weekday/hour grid of rounded cells. Returns (weekday, hour) of the peak."""
    x0, y0, x1, _ = (int(v) for v in box)
    lab_w = 64
    gx0 = x0 + lab_w
    gap = 5
    cw = (x1 - gx0 - gap * 23) / 24
    ch = 30
    top = max((max(r) for r in grid), default=0) or 1
    peak = None
    best = -1.0
    lf = k.font("semibold", 17)
    for d in range(7):
        cy = y0 + d * (ch + gap)
        k.draw_text(img, (x0, cy + ch / 2 + 6), DAYS[d], lf, k.TEXT_3)
        for hr in range(24):
            v = float(grid[d][hr] or 0)
            if v > best:
                best, peak = v, (d, hr)
            cx = gx0 + hr * (cw + gap)
            img.paste(_heat(v / top), (int(cx), int(cy)), k.round_mask(int(cw), ch, 8))
    if peak and best > 0:
        d, hr = peak
        cx = gx0 + hr * (cw + gap)
        cy = y0 + d * (ch + gap)
        k.glow(img, (cx, cy, cx + cw, cy + ch), opacity=0.55, blur=12, radius=8)
        img.paste((255, 214, 222), (int(cx), int(cy)), k.round_mask(int(cw), ch, 8, 2))
    hy = y0 + 7 * (ch + gap) + 26
    hf = k.font("medium", 19)
    for hr in (0, 6, 12, 18, 23):
        cx = gx0 + hr * (cw + gap) + cw / 2
        k.draw_text(img, (cx, hy), f"{hr:02d}h", hf, k.TEXT_3, anchor="ms")
    return peak if best > 0 else None


def _bars(img, box, values: Sequence[float], labels: Sequence[str], focus: int | None = None) -> None:
    """Vertical rounded bars (one series), the focus bar in accent with its value."""
    x0, y0, x1, y1 = (int(v) for v in box)
    n = max(1, len(values))
    slot = (x1 - x0) / n
    bw = min(64, slot * 0.46)
    top = max(values) or 1
    lf, vf = k.font("semibold", 18), k.font("semibold", 22)
    for i, v in enumerate(values):
        cx = x0 + slot * (i + 0.5)
        bh = max(8, (y1 - y0) * float(v) / top) if v else 8
        bx = (cx - bw / 2, y1 - bh, cx + bw / 2, y1)
        hot = i == focus
        k.pill(img, (bx[0], y0, bx[2], y1), fill=(36, 16, 21), stroke=None, stroke_w=0, radius=bw / 2)
        if v:
            if hot:
                k.glow(img, bx, opacity=0.5, blur=16, radius=bw / 2)
            k.pill(img, bx, radius=bw / 2, stroke=None, stroke_w=0,
                   gradient=((0.0, (246, 96, 122)), (1.0, (176, 36, 64))) if hot else
                   ((0.0, (128, 44, 62)), (1.0, (78, 26, 38))))
        if hot or i == len(values) - 1:
            k.draw_text(img, (cx, y1 - bh - 16), k.fmt_count(int(v)), vf, k.TEXT if hot else k.TEXT_2, anchor="ms")
        k.draw_text(img, (cx, y1 + 38), labels[i] if i < len(labels) else "", lf, k.TEXT if hot else k.TEXT_3, anchor="ms")


# -------------------------------------------------------------------- /stats


def group_stats(group_name: str, data: Mapping, photo=None) -> bytes:
    """/stats: hero week total, 30-day sparkline, weekday x hour heatmap, three tiles.

    ``data`` keys: week, prev_week, active_week, members, daily (30 numbers, oldest
    first), heat (7 x 24, monday first), today, first_label, last_label.
    """
    H = 1532
    img = k.canvas(H)
    name = clean(group_name) or "group"
    y = _head(img, 64, "group pulse", name, photo, "last 7 days")
    y += 44
    week, prev = int(data.get("week") or 0), int(data.get("prev_week") or 0)
    _hero_pill(img, (M, y, W - M, y + 236), "messages this week", num(week), _delta(week, prev),
               right=(("active members", num(data.get("active_week") or 0)),
                      ("today", num(data.get("today") or 0))))
    y += 236 + 12 + 36
    # 30-day line
    ph = 350
    _panel(img, (M, y, W - M, y + ph), "last 30 days", "messages per day")
    series = list(data.get("daily") or [])[-30:]
    if len(series) >= 2 and any(series):
        _sparkline(img, (M + 56, y + 136, W - M - 56, y + ph - 76), series,
                   (str(data.get("first_label") or ""), str(data.get("last_label") or "today")))
    else:
        k.draw_text(img, (W // 2, y + ph // 2 + 30), "no messages recorded yet", k.font("medium", 28), k.TEXT_2,
                    anchor="ms")
    y += ph + 24
    # heatmap
    hh = 410
    _panel(img, (M, y, W - M, y + hh), "when the group talks", "local time")
    heat = data.get("heat") or [[0] * 24 for _ in range(7)]
    peak = _heatmap(img, (M + 40, y + 92, W - M - 40, y + hh), heat)
    y += hh + 24
    # tiles
    third = (W - 2 * M - 2 * 20) // 3
    busiest = "—"
    peak_txt = "—"
    if peak:
        totals = [sum(r) for r in heat]
        busiest = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[
            max(range(7), key=lambda i: totals[i])]
        peak_txt = f"{peak[1]:02d}:00"
    k.tile(img, (M, y, M + third, y + 150), "peak hour", peak_txt, value_size=44, sub="most messages")
    k.tile(img, (M + third + 20, y, M + 2 * third + 20, y + 150), "busiest day", busiest, value_size=40,
           sub="last 30 days")
    k.tile(img, (W - M - third, y, W - M, y + 150), "members", num(data.get("members") or 0), value_size=44,
           sub="ever counted")
    return k.encode(img)


# ------------------------------------------------------------------- /streak


def streak(name: str, username, data: Mapping, avatar=None) -> bytes:
    """/streak: days in a row hero, 5-week calendar of active days, three tiles.

    ``data`` keys: current, best, active_30, today, alive (bool: active today),
    calendar (35 ints, oldest first, last = today).
    """
    H = 1170
    img = k.canvas(H)
    nm = clean(name) or "member"
    y = _head(img, 64, "streak", nm, avatar, handle(username) or "daily activity")
    y += 44
    cur = int(data.get("current") or 0)
    alive = bool(data.get("alive"))
    cap = ("active today · keep it going" if alive else "say something today to keep it") if cur else \
        "send a message today to start one"
    x0, y0, x1, y1 = M, y, W - M, y + 236
    k.focus_pill(img, (x0, y0, x1, y1), radius=60, lift=12)
    k.label(img, (x0 + 60, y0 + 58), "current streak", size=17, fill=(206, 198, 201))
    hw = k.hero(img, (x0 + 54, y0 + 150), str(cur), 96)
    k.draw_text(img, (x0 + 54 + hw + 18, y0 + 150), "day" if cur == 1 else "days", k.font("semibold", 38),
                (226, 196, 204))
    k.draw_text(img, (x0 + 60, y0 + 196), cap, k.font("medium", 25), (214, 160, 172))
    # flame-free: a ring of this week's progress (days active out of 7)
    cal = [int(v or 0) for v in (data.get("calendar") or [])][-35:]
    cal = [0] * (35 - len(cal)) + cal
    last7 = sum(1 for v in cal[-7:] if v)
    rcx, rcy = x1 - 150, (y0 + y1) // 2
    k.ring(img, (rcx, rcy), 156, last7 / 7, width=14)
    k.draw_text(img, (rcx, rcy + 10), f"{last7}/7", k.font("bold", 36), k.TEXT, anchor="ms")
    k.draw_text(img, (rcx, rcy + 40), "this week", k.font("medium", 18), k.TEXT_2, anchor="ms")
    y = y1 + 12 + 36
    # calendar: 5 weeks x 7 days, today = last cell, accent intensity by messages
    ph = 420
    _panel(img, (M, y, W - M, y + ph), "last 5 weeks", "one dot per day")
    top = max(cal) or 1
    gx0, gx1 = M + 120, W - M - 64
    cols = 7
    step = (gx1 - gx0) / (cols - 1)
    d = 46
    import datetime as dt
    today = dt.date.today() if data.get("today_date") is None else data["today_date"]
    start = today - dt.timedelta(days=34)
    lf = k.font("semibold", 17)
    # weekday headers aligned to the calendar's first column
    for c in range(cols):
        wd = (start + dt.timedelta(days=c)).weekday()
        k.draw_text(img, (gx0 + c * step, y + 112), DAYS[wd], lf, k.TEXT_3, anchor="ms")
    for i, v in enumerate(cal):
        r, c = divmod(i, cols)
        cx, cy = gx0 + c * step, y + 160 + r * 54
        if c == 0:
            dd = start + dt.timedelta(days=i)
            k.draw_text(img, (M + 40, cy + 7), f"{dd.day:02d}/{dd.month:02d}", k.font("medium", 18), k.TEXT_3)
        is_today = i == len(cal) - 1
        if v:
            col = _heat(0.35 + 0.65 * v / top)
            k.dot(img, (cx, cy), d - 10, col)
        else:
            k.dot(img, (cx, cy), d - 10, (30, 13, 17), ring=(62, 30, 37), ring_w=1.5)
        if is_today:
            k.glow(img, (cx - 20, cy - 20, cx + 20, cy + 20), opacity=0.55, blur=12)
            rd = d + 2
            img.paste((255, 214, 222), (int(round(cx - rd / 2)), int(round(cy - rd / 2))), k.circle_mask(rd, 2.5))
            k.dot(img, (cx, cy), d - 10, _heat(0.35 + 0.65 * v / top) if v else (30, 13, 17))
    y += ph + 24
    third = (W - 2 * M - 2 * 20) // 3
    k.tile(img, (M, y, M + third, y + 150), "best streak", f"{int(data.get('best') or 0)} d", value_size=44,
           sub="all time")
    k.tile(img, (M + third + 20, y, M + 2 * third + 20, y + 150), "active days", f"{int(data.get('active_30') or 0)}/30",
           value_size=44, sub="last 30 days")
    k.tile(img, (W - M - third, y, W - M, y + 150), "today", num(data.get("today_count") or 0), value_size=44,
           sub="messages")
    return k.encode(img)


# -------------------------------------------------------------------- /recap


def weekly_recap(group_name: str, data: Mapping, photo=None, top_photos: Sequence = ()) -> bytes:
    """Sunday recap: week total + delta, messages per day bars, top 3 on the rail, tiles.

    ``data`` keys: week, prev_week, range_label, per_day (7 numbers), day_labels (7),
    top (list of {name, username, messages}), active, peak_hour, newcomers.
    """
    top = list(data.get("top") or [])[:3]
    rows_h = len(top) * c.REST_H + max(0, len(top) - 1) * c.GAP
    H = 1000 + (rows_h + 70 if top else 0)
    img = k.canvas(H)
    name = clean(group_name) or "group"
    y = _head(img, 64, "weekly recap", name, photo, str(data.get("range_label") or "this week"))
    y += 44
    week, prev = int(data.get("week") or 0), int(data.get("prev_week") or 0)
    _hero_pill(img, (M, y, W - M, y + 236), "messages this week", num(week), _delta(week, prev),
               right=(("active members", num(data.get("active") or 0)),
                      ("peak hour", str(data.get("peak_hour") or "—"))))
    y += 236 + 12 + 36
    ph = 400
    per = [int(v or 0) for v in (data.get("per_day") or [0] * 7)][-7:]
    _panel(img, (M, y, W - M, y + ph), "messages per day")
    best = max(range(len(per)), key=lambda i: per[i]) if any(per) else None
    _bars(img, (M + 70, y + 110, W - M - 70, y + ph - 80), per, list(data.get("day_labels") or DAYS), best)
    y += ph + 24
    if top:
        k.label(img, (M, y + 34), "most active", size=16)
        k.rail(img, c.RAIL_X, y + 50, H, width=4, fade=60)
        rows = [dict(rank=i + 1, name=clean(e.get("name")) or handle(e.get("username")) or "member",
                     value=e.get("messages", 0), avatar=top_photos[i] if i < len(top_photos) else None)
                for i, e in enumerate(top)]
        _rail_rows(img, rows, y + 70, None)
        y += 70 + rows_h + 40
    return k.encode(img)


# -------------------------------------------------------------------- /status


def _state_chip(img, xy, text: str, ok: bool) -> None:
    x, y = xy
    f = k.font("semibold", 22)
    w = k.text_width(text, f) + 64
    col = (92, 214, 150) if ok else (240, 180, 80)
    k.pill(img, (x - w, y - 24, x, y + 24), fill=(28, 13, 17), stroke=(70, 34, 42), stroke_w=1.5)
    k.glow(img, (x - w + 18, y - 6, x - w + 30, y + 6), color=col, opacity=0.6, blur=8)
    k.dot(img, (x - w + 24, y), 12, col)
    k.draw_text(img, (x - w + 42, y + 8), text, f, k.TEXT)


def bot_status(data: Mapping) -> bytes:
    """/status (admins): health chip, uptime hero, loop latency sparkline, tiles.

    ``data`` keys: ok (bool), state_text, uptime, lag (list of ms, oldest first), lag_p50,
    lag_p95, voice, voice_sub, music, music_sub, memory, memory_sub, tasks, incidents, version.
    """
    H = 1210
    img = k.canvas(H)
    k.kicker(img, (M, 108), "system")
    f = k.font("bold", 56)
    k.draw_text(img, (M - 2, 172), "bot status", f, k.TEXT)
    _state_chip(img, (W - M, 150), str(data.get("state_text") or "running"), bool(data.get("ok", True)))
    y = 232
    _hero_pill(img, (M, y, W - M, y + 236), "uptime", str(data.get("uptime") or "—"),
               str(data.get("version") or ""),
               right=(("loop p50", str(data.get("lag_p50") or "—")), ("loop p95", str(data.get("lag_p95") or "—"))))
    y += 236 + 12 + 36
    ph = 320
    lag = [float(v or 0) for v in (data.get("lag") or [])][-90:]
    _panel(img, (M, y, W - M, y + ph), "event loop delay", "ms · last 15 min")
    if len(lag) >= 2:
        _sparkline(img, (M + 56, y + 136, W - M - 56, y + ph - 70), lag, ("", "now"))
    else:
        k.draw_text(img, (W // 2, y + ph // 2 + 24), "collecting samples", k.font("medium", 28), k.TEXT_2, anchor="ms")
    y += ph + 24
    half = (W - 2 * M - 20) // 2
    k.tile(img, (M, y, M + half, y + 150), "voice", str(data.get("voice") or "—"), value_size=40,
           sub=str(data.get("voice_sub") or ""))
    k.tile(img, (M + half + 20, y, W - M, y + 150), "music", str(data.get("music") or "—"), value_size=40,
           sub=str(data.get("music_sub") or ""))
    y += 150 + 20
    k.tile(img, (M, y, M + half, y + 150), "memory", str(data.get("memory") or "—"), value_size=40,
           sub=str(data.get("memory_sub") or ""))
    k.tile(img, (M + half + 20, y, W - M, y + 150), "background tasks", str(data.get("tasks") or "—"), value_size=40,
           sub=str(data.get("incidents") or ""))
    return k.encode(img)


def warm() -> None:
    _heat(0.5)
