"""Behanc cards. Each card is a pure function: data in, encoded image bytes out."""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Iterable, Mapping, Sequence

from PIL import Image

from . import kit as k

NAME_REST = (230, 221, 223)
META_FOCUS = (214, 202, 205)

# ------------------------------------------------------------------- entries


def _entry(e: Any, i: int) -> dict:
    """Accept a mapping or a tuple (rank, name, value[, avatar[, meta]])."""
    if isinstance(e, Mapping):
        d = dict(e)
    else:
        seq = list(e) + [None] * 5
        d = {"rank": seq[0], "name": seq[1], "value": seq[2], "avatar": seq[3], "meta": seq[4]}
    d.setdefault("rank", i + 1)
    d["name"] = str(d.get("name") or "unknown")
    if not d.get("meta"):
        v = d.get("value")
        unit = d.get("unit", "msg")
        d["meta"] = f"{k.fmt_count(v)} {unit}".strip() if v is not None else ""
    return d


def _rank_text(rank) -> str:
    return f"#{rank}"


# -------------------------------------------------------------- rank timeline

# geometry measured on the reference (1200 px wide)
RAIL_X = 226
NUM_RIGHT = 176
REST_X0, REST_X1, REST_H = 275, 1155, 132
FOCUS_X0, FOCUS_X1, FOCUS_H = 270, 1160, 186
LIFT = 14
GAP, FOCUS_GAP = 22, 34
PAD_Y = 70


def _rest_row(img, e: dict, y0: int, x0=REST_X0, x1=REST_X1, h=REST_H, num_size=46) -> None:
    cy = y0 + h // 2
    k.pill(img, (x0, y0, x1, y0 + h))
    # timeline marker + connector
    k.line(img, (RAIL_X + 14, cy, x0 + 1, cy), k.CONNECTOR, 3)
    k.dot(img, (RAIL_X, cy), 29, (10, 4, 6), ring=k.RING, ring_w=3)
    k.draw_text(img, (NUM_RIGHT, cy + num_size * 0.37), _rank_text(e["rank"]), k.font("bold", num_size),
                k.NUMBER, anchor="rs", tracking=-0.5)
    d = int(h * 0.64)
    ax = x0 + 25 + d // 2
    k.paste_avatar(img, (ax, cy), d, e.get("avatar"), e["name"])
    tx = ax + d // 2 + 34
    maxw = x1 - tx - 48
    name_f = k.font("bold", 37)
    k.draw_text(img, (tx, cy - 3), k.fit(e["name"], name_f, maxw), name_f, NAME_REST)
    meta_f = k.font("regular", 26)
    k.draw_text(img, (tx + 1, cy + 35), k.fit(e["meta"], meta_f, maxw), meta_f, k.TEXT_2)


_DOT_CACHE: dict = {}


def _focus_dot(img, center) -> None:
    cx, cy = center
    k.dot(img, (cx, cy), 50, (12, 2, 5))
    if "red" not in _DOT_CACHE:
        g = k.vgradient(38, 38, ((0.0, (186, 28, 58)), (1.0, (234, 64, 92)))).rotate(90)
        g = g.transpose(Image.FLIP_LEFT_RIGHT)
        _DOT_CACHE["red"] = g
    g = _DOT_CACHE["red"]
    img.paste(g, (int(cx - 19), int(cy - 19)), k.circle_mask(38))


def _focus_row(img, e: dict, y0: int, label: str) -> None:
    x0, x1, h = FOCUS_X0, FOCUS_X1, FOCUS_H
    cy = y0 + h // 2
    k.focus_pill(img, (x0, y0, x1, y0 + h), lift=LIFT)
    k.line(img, (RAIL_X + 20, cy - 2, x0 + 2, cy - 2), (196, 48, 80), 3)
    _focus_dot(img, (RAIL_X, cy - 3))
    num_f = k.font("bold", 74)
    num = _rank_text(e["rank"])
    k.text_glow(img, (NUM_RIGHT, cy + 25), num, num_f, color=k.ACCENT, opacity=0.6, blur=12, anchor="rs", tracking=-3)
    k.draw_text(img, (NUM_RIGHT, cy + 25), num, num_f, k.TEXT, anchor="rs", tracking=-3)
    if label:
        k.label(img, (NUM_RIGHT + 6, cy - 54), label, size=19, fill=(206, 198, 201), anchor="rs")
    d = 126
    ax = x0 + 30 + d // 2
    k.paste_avatar(img, (ax, cy), d, e.get("avatar"), e["name"], shadow=True, stroke=(110, 60, 72))
    tx = ax + d // 2 + 44
    maxw = x1 - tx - 60
    name_f = k.fit_size(e["name"], "bold", 52, 40, maxw)
    k.draw_text(img, (tx, cy - 10), k.fit(e["name"], name_f, maxw), name_f, k.TEXT)
    meta_f = k.font("regular", 38)
    k.draw_text(img, (tx + 1, cy + 40), k.fit(e["meta"], meta_f, maxw), meta_f, META_FOCUS)


def rank_timeline(entries: Sequence[Any], focus_index: int, label: str = "RANK", fmt: str = "JPEG") -> bytes:
    """Ranking window around one member (the reference design).

    ``entries``: the visible window, top to bottom (mapping with rank, name,
    value|meta, avatar bytes; or tuples). ``focus_index`` picks the highlighted
    one. With 4+ entries the first and last fade out (blur + dim) unless focused.
    """
    items = [_entry(e, i) for i, e in enumerate(entries)]
    if not items:
        return info("ranking", ["no ranking yet"], label=label, fmt=fmt)
    focus_index = max(0, min(int(focus_index), len(items) - 1))

    # vertical layout
    ys, y = [], PAD_Y
    for i in range(len(items)):
        if i:
            y += FOCUS_GAP if focus_index in (i, i - 1) else GAP
        ys.append(y)
        y += (FOCUS_H + LIFT) if i == focus_index else REST_H
    height = y + PAD_Y + 1

    img = k.canvas(height)
    k.rail(img, RAIL_X, 0, height, width=4, fade=90)
    base = img.copy()  # what faded rows dissolve into (keeps the rail through them)

    faded = []
    if len(items) >= 4:
        faded = [i for i in (0, len(items) - 1) if i != focus_index]
    order = [i for i in range(len(items)) if i != focus_index] + [focus_index]
    for i in order:
        if i == focus_index:
            _focus_row(img, items[i], ys[i], label)
        else:
            _rest_row(img, items[i], ys[i])
            if i in faded:
                pad = 12
                y0, y1 = ys[i] - pad, ys[i] + REST_H + pad
                k.fade(img, (0, y0, img.width, y1), blur=3.2, opacity=0.68, base=base)
                # keep the rail crisp through the faded row (but not over its dot)
                cy = ys[i] + REST_H // 2
                for a, b in ((max(0, y0), cy - 16), (cy + 16, min(height, y1))):
                    if b > a:
                        img.paste(base.crop((RAIL_X - 3, a, RAIL_X + 3, b)), (RAIL_X - 3, a))
    return k.encode(img, fmt)


# ---------------------------------------------------------------- leaderboard

LB_NUM_RIGHT, LB_RAIL_X, LB_X0, LB_X1 = 130, 176, 220, 1152
LB_H, LB_GAP = 112, 16


def _header(img, title: str, kicker: str, y: int = 72, maxw: float = 1104) -> int:
    """Kicker label + big title. Returns the y below the header."""
    if kicker:
        k.dot(img, (k.MARGIN + 5, y - 6), 10, k.ACCENT)
        k.label(img, (k.MARGIN + 22, y), kicker, size=17, fill=k.TEXT_3)
        y += 62
    else:
        y += 30
    f = k.fit_size(title, "bold", 56, 40, maxw)
    k.draw_text(img, (k.MARGIN - 2, y), k.fit(title, f, maxw), f, k.TEXT)
    return y + 44


def leaderboard(title: str, entries: Sequence[Any], period: str = "", fmt: str = "JPEG") -> bytes:
    """Top-N list: rail + numbers + pills; #1 gets a quiet version of the focus."""
    items = [_entry(e, i) for i, e in enumerate(entries)]
    if not items:
        return info(title or "leaderboard", ["nobody ranked yet"], label=period, fmt=fmt)
    head_h = 72 + 62 + 44 + 40 if period else 72 + 30 + 44 + 40
    height = head_h + len(items) * (LB_H + LB_GAP) - LB_GAP + 64
    img = k.canvas(height)
    y = _header(img, title, period) + 40
    k.rail(img, LB_RAIL_X, y - 24, height, width=3, fade=70)
    for i, e in enumerate(items):
        y0 = y + i * (LB_H + LB_GAP)
        cy = y0 + LB_H // 2
        first = i == 0
        if first:
            k.glow(img, (LB_X0, y0, LB_X1, y0 + LB_H), opacity=0.28, blur=22, offset=(0, 4))
            k.pill(img, (LB_X0, y0, LB_X1, y0 + LB_H),
                   gradient=((0.0, (66, 36, 43)), (1.0, (38, 16, 20))),
                   stroke_gradient=((0.0, (238, 120, 140)), (0.5, (160, 54, 74)), (1.0, (70, 26, 34))), stroke_w=2)
            k.line(img, (LB_RAIL_X + 14, cy, LB_X0 + 1, cy), (196, 48, 80), 3)
            k.dot(img, (LB_RAIL_X, cy), 34, (12, 2, 5))
            k.dot(img, (LB_RAIL_X, cy), 24, k.ACCENT)
        else:
            k.pill(img, (LB_X0, y0, LB_X1, y0 + LB_H))
            k.line(img, (LB_RAIL_X + 11, cy, LB_X0 + 1, cy), k.CONNECTOR, 2)
            k.dot(img, (LB_RAIL_X, cy), 22, (10, 4, 6), ring=k.RING, ring_w=2.5)
        num_f = k.font("bold", 40)
        if first:
            k.text_glow(img, (LB_NUM_RIGHT, cy + 15), _rank_text(e["rank"]), num_f, opacity=0.55, blur=10,
                        anchor="rs", tracking=-0.5)
        k.draw_text(img, (LB_NUM_RIGHT, cy + 15), _rank_text(e["rank"]), num_f,
                    k.TEXT if i < 3 else k.NUMBER, anchor="rs", tracking=-0.5)
        d = 76
        ax = LB_X0 + 18 + d // 2
        k.paste_avatar(img, (ax, cy), d, e.get("avatar"), e["name"], shadow=first)
        tx = ax + d // 2 + 28
        meta_f = k.font("medium", 26)
        meta = e["meta"]
        mw = meta_f.getlength(meta)
        name_f = k.font("bold", 34)
        k.draw_text(img, (tx, cy + 12), k.fit(e["name"], name_f, LB_X1 - tx - mw - 90), name_f,
                    k.TEXT if first else NAME_REST)
        k.draw_text(img, (LB_X1 - 44, cy + 10), meta, meta_f, META_FOCUS if first else k.TEXT_2, anchor="rs")
    return k.encode(img, fmt)


# -------------------------------------------------------------------- profile


def profile(name: str, avatar: Any, stats: Sequence[tuple[str, Any]], rank: Any = None,
            subtitle: str = "", fmt: str = "JPEG") -> bytes:
    """One member: big avatar, name, rank hero number, stat tiles."""
    stats = [(str(a), str(b)) for a, b in (stats or [])][:9]
    cols = 3 if (len(stats) > 4 or len(stats) == 3) else max(1, min(2, len(stats)))
    rows = (len(stats) + cols - 1) // cols if stats else 0
    tile_h, gap = 136, 20
    top_h = 360
    height = top_h + (rows * (tile_h + gap) - gap + 64 if rows else 24)
    img = k.canvas(height)

    # avatar with a hot ring + glow
    d = 216
    cx, cy = k.MARGIN + 8 + d // 2, 72 + d // 2
    k.glow(img, (cx - d // 2, cy - d // 2, cx + d // 2, cy + d // 2), opacity=0.4, blur=26, offset=(0, 6))
    k.dot(img, (cx, cy), d + 12, (14, 3, 6))
    k.dot(img, (cx, cy), d + 6, (0, 0, 0), ring=k.STROKE_HI, ring_w=2.5)
    k.paste_avatar(img, (cx, cy), d, avatar, name, stroke=None)

    tx = cx + d // 2 + 48
    right = k.WIDTH - k.MARGIN
    rank_w = 0
    if rank is not None and str(rank) != "":
        num = _rank_text(rank)
        nf = k.font("bold", 84)
        rank_w = k.text_width(num, nf, -3) + 32
        k.label(img, (right + 4, cy - 34), "RANK", size=18, fill=(206, 198, 201), anchor="rs")
        k.text_glow(img, (right, cy + 44), num, nf, opacity=0.6, blur=14, anchor="rs", tracking=-3)
        k.draw_text(img, (right, cy + 44), num, nf, k.TEXT, anchor="rs", tracking=-3)
    maxw = right - tx - rank_w
    name_f = k.fit_size(name, "bold", 60, 40, maxw)
    k.draw_text(img, (tx, cy + 4), k.fit(name, name_f, maxw), name_f, k.TEXT)
    sub = subtitle or "member profile"
    sf = k.font("medium", 28)
    k.draw_text(img, (tx + 2, cy + 50), k.fit(sub, sf, maxw), sf, k.TEXT_2)

    # stat tiles
    if stats:
        x0, x1 = k.MARGIN, k.WIDTH - k.MARGIN
        tw = (x1 - x0 - gap * (cols - 1)) / cols
        y = top_h
        vf = k.font("bold", 44)
        for idx, (lab, val) in enumerate(stats):
            r, c = divmod(idx, cols)
            bx0 = int(x0 + c * (tw + gap))
            by0 = y + r * (tile_h + gap)
            bx1 = int(bx0 + tw)
            k.pill(img, (bx0, by0, bx1, by0 + tile_h), radius=40)
            k.label(img, (bx0 + 36, by0 + 50), k.fit(lab.upper(), k.font("semibold", 16), tw - 72, 3.2), size=16)
            k.draw_text(img, (bx0 + 34, by0 + 104), k.fit(val, vf, tw - 68), vf, k.TEXT)
    return k.encode(img, fmt)


# ---------------------------------------------------------------- now playing


@lru_cache(maxsize=8)
def _vinyl(size: int) -> Image.Image:
    """Cover fallback: a quiet record on the surface gradient."""
    im = k.vgradient(size, size, ((0.0, (58, 26, 33)), (1.0, (26, 10, 13)))).copy()
    c = size / 2
    k.dot(im, (c, c), int(size * 0.8), (10, 3, 5))
    for f in (0.72, 0.62, 0.52, 0.44):
        k.dot(im, (c, c), int(size * f), (34, 14, 19), ring=(34, 14, 19), ring_w=1.2)
        k.dot(im, (c, c), int(size * f) - 3, (10, 3, 5))
    k.dot(im, (c, c), int(size * 0.3), k.ACCENT)
    k.dot(im, (c, c), int(size * 0.045), (10, 3, 5))
    return im


def now_playing(title: str, artist: str, cover: Any, elapsed: float, duration: float,
                requester: str = "", fmt: str = "JPEG") -> bytes:
    """Music card: cover, title, artist, a thin red progress bar."""
    H = 520
    img = k.canvas(H)
    size = 344
    x, y = k.MARGIN + 16, 88
    k.glow(img, (x, y, x + size, y + size), opacity=0.34, blur=30, radius=36, offset=(0, 10))
    art = k.cover_image(cover, size, size) or _vinyl(size)
    img.paste(art, (x, y), k.round_mask(size, size, 36))
    img.paste((90, 44, 54), (x, y), k.round_mask(size, size, 36, 1.5))

    tx, right = x + size + 56, k.WIDTH - k.MARGIN - 16
    maxw = right - tx
    k.dot(img, (tx + 5, 128 - 6), 10, k.ACCENT)
    k.label(img, (tx + 22, 128), "now playing", size=17)
    tf = k.font("bold", 52)
    lines = k.wrap(title or "unknown title", tf, maxw, max_lines=2)
    ty = 196
    for ln in lines:
        k.draw_text(img, (tx - 2, ty), ln, tf, k.TEXT)
        ty += 62
    af = k.font("medium", 30)
    k.draw_text(img, (tx, ty - 8), k.fit(artist or "", af, maxw), af, k.TEXT_2)

    # progress
    dur = max(0.0, float(duration or 0))
    el = min(max(0.0, float(elapsed or 0)), dur) if dur else 0.0
    frac = (el / dur) if dur else 0.0
    by = 392
    k.pill(img, (tx, by - 3, right, by + 3), fill=(58, 24, 32), stroke=None, stroke_w=0)
    fx = int(tx + (right - tx) * frac)
    if fx - tx >= 6:
        k.glow(img, (tx, by - 3, fx, by + 3), opacity=0.5, blur=10)
        k.pill(img, (tx, by - 3, fx, by + 3), fill=k.ACCENT, stroke=None, stroke_w=0)
    k.glow(img, (fx - 9, by - 9, fx + 9, by + 9), opacity=0.6, blur=10)
    k.dot(img, (fx, by), 20, (250, 236, 240))
    mf = k.font("medium", 22)
    k.draw_text(img, (tx, by + 42), k.fmt_time(el), mf, k.TEXT_2)
    k.draw_text(img, (right, by + 42), k.fmt_time(dur) if dur else "live", mf, k.TEXT_2, anchor="rs")
    if requester:
        rf = k.font("semibold", 24)
        lw = k.label(img, (tx, 334), "req", size=16)
        k.draw_text(img, (tx + lw + 14, 334), k.fit(str(requester), rf, maxw - lw - 14), rf, (206, 196, 199))
    return k.encode(img, fmt)


# ----------------------------------------------------------------------- info


def info(title: str, lines: Iterable[Any] = (), label: str = "", fmt: str = "JPEG") -> bytes:
    """Generic card: kicker + title, then a glass panel of lines.

    A line is a string (wrapped paragraph) or a (key, value) pair (table row).
    """
    lines = list(lines or [])
    x0, x1 = k.MARGIN, k.WIDTH - k.MARGIN
    pad, vpad = 44, 30
    inner = x1 - x0 - 2 * pad
    body_f = k.font("regular", 30)
    key_f, val_f = k.font("medium", 28), k.font("semibold", 30)

    # measure
    blocks: list[tuple[str, Any, int]] = []
    for ln in lines:
        if isinstance(ln, (tuple, list)) and len(ln) >= 2:
            blocks.append(("row", (str(ln[0]), str(ln[1])), 84))
        else:
            wrapped = k.wrap(str(ln), body_f, inner, max_lines=6)
            blocks.append(("text", wrapped, 46 * len(wrapped) + 22))
    panel_h = sum(b[2] for b in blocks) + 2 * vpad + (12 if blocks and blocks[-1][0] == "text" else 0) if blocks else 0
    head = 72 + (62 if label else 30) + 44 + 40
    height = head + panel_h + (56 if blocks else 16)
    img = k.canvas(height)
    y = _header(img, title, label) + 40
    if not blocks:
        return k.encode(img, fmt)
    k.pill(img, (x0, y, x1, y + panel_h), radius=44)
    cy = y + vpad
    prev = None
    for kind, data, h in blocks:
        if kind == "row":
            if prev == "row":
                k.line(img, (x0 + pad, cy, x1 - pad, cy), (50, 24, 30), 1)
            key, val = data
            vw = min(val_f.getlength(val), inner * 0.6)
            k.draw_text(img, (x0 + pad, cy + 52), k.fit(key, key_f, inner - vw - 32), key_f, k.TEXT_2)
            k.draw_text(img, (x1 - pad, cy + 52), k.fit(val, val_f, inner * 0.6), val_f, k.TEXT, anchor="rs")
        else:
            ty = cy + 34
            for ln in data:
                k.draw_text(img, (x0 + pad, ty), ln, body_f, (226, 216, 219))
                ty += 46
        cy += h
        prev = kind
    return k.encode(img, fmt)


def warm() -> None:
    """Build fonts, masks and backgrounds once (call at startup on the tablet)."""
    rows = [(i + 1, "member", 100 - i) for i in range(5)]
    rank_timeline(rows, 2)
    leaderboard("top", rows, "today")
    profile("member", None, [("messages", "1")], 1)
    now_playing("title", "artist", None, 1, 2, "member")
    info("status", ["ok", ("a", "b")])
