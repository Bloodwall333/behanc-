"""/compare (two members head to head) and /hours (personal activity clock) cards.

Plain data in, JPEG bytes out, drawn only with ``kit`` (docs/DESIGN.md).
"""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from PIL import Image, ImageDraw, ImageFilter

from . import kit as k
from .insights import _head, _panel
from .renders import clean, handle, num

W, M = k.WIDTH, k.MARGIN


def _name(data: Mapping) -> str:
    return clean(data.get("name") or "member", 60) or "member"


# -------------------------------------------------------------------- compare

COMPARE_ROWS = (
    ("messages · 30 days", "m30"),
    ("messages · 7 days", "m7"),
    ("active days · 30", "days30"),
    ("current streak", "streak"),
    ("best streak", "best"),
    ("total xp", "xp"),
)


def compare(a: Mapping, b: Mapping, photo_a=None, photo_b=None) -> bytes:
    """Head to head. ``a``/``b``: name, username, peak_hour and the COMPARE_ROWS keys."""
    H = 1400
    img = k.canvas(H)
    k.kicker(img, (W // 2, 92), "head to head", anchor="ms")
    wins = [0, 0]
    for _, key in COMPARE_ROWS:
        va, vb = int(a.get(key) or 0), int(b.get(key) or 0)
        if va != vb:
            wins[0 if va > vb else 1] += 1
    lead = 0 if wins[0] > wins[1] else 1 if wins[1] > wins[0] else None
    # portraits
    d = 196
    for side, (who, photo) in enumerate(((a, photo_a), (b, photo_b))):
        cx = W // 4 + 10 if side == 0 else W - W // 4 - 10
        cy = 260
        if lead == side:
            k.ring_avatar(img, (cx, cy), d, photo, _name(who))
        else:
            k.dot(img, (cx, cy), d + 6, (0, 0, 0), ring=k.STROKE_REST, ring_w=2)
            k.paste_avatar(img, (cx, cy), d, photo, _name(who), stroke=None)
        nf = k.fit_size(_name(who), "bold", 40, 28, W / 2 - 120)
        k.draw_text(img, (cx, cy + d // 2 + 70), k.fit(_name(who), nf, W / 2 - 120), nf, k.TEXT, anchor="ms")
        sub = handle(who.get("username")) or "member"
        k.draw_text(img, (cx, cy + d // 2 + 108), sub, k.font("medium", 23), k.TEXT_2, anchor="ms")
    # VS medallion
    vx, vy = W // 2, 260
    k.glow(img, (vx - 46, vy - 46, vx + 46, vy + 46), opacity=0.5, blur=30)
    k.dot(img, (vx, vy), 92, (40, 14, 20), ring=k.STROKE_HI, ring_w=2.5)
    k.draw_text(img, (vx, vy + 2), "VS", k.font("bold", 32), k.TEXT, anchor="mm")
    # score pill
    sy = 520
    box = (W // 2 - 230, sy, W // 2 + 230, sy + 140)
    k.focus_pill(img, box, radius=56, lift=10)
    k.label(img, (W // 2, sy + 44), "categories won", size=15, fill=(206, 198, 201), anchor="ms")
    k.hero(img, (W // 2, sy + 116), f"{wins[0]} – {wins[1]}", 64, anchor="ms")
    # rows: mirrored split bars
    y = 720
    row_h = 96
    half = (W - 2 * M - 80) / 2
    midx = W // 2
    for lab, key in COMPARE_ROWS:
        va, vb = int(a.get(key) or 0), int(b.get(key) or 0)
        top = max(va, vb) or 1
        k.label(img, (midx, y + 22), lab, size=15, anchor="ms")
        by = y + 44
        bh = 16
        for side, v in enumerate((va, vb)):
            win = v > (vb if side == 0 else va)
            frac = v / top
            if side == 0:
                x1 = midx - 40
                x0 = int(x1 - half * 0.78)
                k.pill(img, (x0, by, x1, by + bh), fill=k.TRACK, stroke=None, stroke_w=0)
                if frac > 0:
                    fx = int(x1 - max(bh, (x1 - x0) * frac))
                    if win:
                        k.glow(img, (fx, by, x1, by + bh), opacity=0.45, blur=10)
                    k.pill(img, (fx, by, x1, by + bh), fill=k.ACCENT if win else k.ACCENT_DIM, stroke=None, stroke_w=0)
                k.draw_text(img, (x0 - 22, by + bh), num(v), k.font("semibold", 30), k.TEXT if win else k.TEXT_2,
                            anchor="rs")
            else:
                x0 = midx + 40
                x1 = int(x0 + half * 0.78)
                k.pill(img, (x0, by, x1, by + bh), fill=k.TRACK, stroke=None, stroke_w=0)
                if frac > 0:
                    fx = int(x0 + max(bh, (x1 - x0) * frac))
                    if win:
                        k.glow(img, (x0, by, fx, by + bh), opacity=0.45, blur=10)
                    k.pill(img, (x0, by, fx, by + bh), fill=k.ACCENT if win else k.ACCENT_DIM, stroke=None, stroke_w=0)
                k.draw_text(img, (x1 + 22, by + bh), num(v), k.font("semibold", 30), k.TEXT if win else k.TEXT_2)
        y += row_h
    # peak hours, side by side
    y += 10
    k.line(img, (M + 40, y, W - M - 40, y), (50, 24, 30), 1)
    k.label(img, (midx, y + 52), "peak hour", size=15, anchor="ms")
    for side, who in enumerate((a, b)):
        x = M + 40 if side == 0 else W - M - 40
        k.draw_text(img, (x, y + 56), str(who.get("peak_hour") or "—"), k.font("semibold", 34), k.TEXT,
                    anchor="ls" if side == 0 else "rs")
    return k.encode(img)


# ---------------------------------------------------------------------- hours


def _clock(img, center, r_in: int, r_out: int, hours: Sequence[int]) -> int | None:
    """24 radial bars (midnight at the top, clockwise). Returns the peak hour."""
    cx, cy = center
    top = max(hours) or 0
    peak = max(range(24), key=lambda h: hours[h]) if top else None
    S = 4
    size = (r_out + 60) * 2
    track = Image.new("L", (size * S, size * S), 0)
    fill = Image.new("L", (size * S, size * S), 0)
    hot = Image.new("L", (size * S, size * S), 0)
    dt, df, dh = ImageDraw.Draw(track), ImageDraw.Draw(fill), ImageDraw.Draw(hot)
    c = size * S / 2
    bw = 2 * math.pi * r_in / 24 * 0.52 * S
    for h in range(24):
        ang = math.radians(h * 15 - 90)
        frac = hours[h] / top if top else 0
        r1 = r_in + (r_out - r_in) * max(0.06, frac)
        for layer, rr in ((dt, r_out), ((dh if h == peak else df), r1 if frac else None)):
            if rr is None:
                continue
            x0, y0 = c + r_in * S * math.cos(ang), c + r_in * S * math.sin(ang)
            x1, y1 = c + rr * S * math.cos(ang), c + rr * S * math.sin(ang)
            layer.line((x0, y0, x1, y1), fill=255, width=int(bw))
            for x, y in ((x0, y0), (x1, y1)):
                layer.ellipse((x - bw / 2, y - bw / 2, x + bw / 2, y + bw / 2), fill=255)
    track, fill, hot = (m.resize((size, size), Image.BOX) for m in (track, fill, hot))
    ox, oy = int(cx - size / 2), int(cy - size / 2)
    img.paste(k.TRACK, (ox, oy), k.scale_mask(track, 0.55))
    img.paste(k.ACCENT_DIM, (ox, oy), fill)
    halo = hot.resize((size // 4, size // 4), Image.BILINEAR).filter(ImageFilter.GaussianBlur(5))
    img.paste(k.ACCENT, (ox, oy), k.scale_mask(halo.resize((size, size), Image.BILINEAR), 0.9))
    img.paste((255, 104, 132), (ox, oy), hot)
    # hour ticks
    tf = k.font("semibold", 20)
    for h in (0, 6, 12, 18):
        ang = math.radians(h * 15 - 90)
        rr = r_out + 34
        k.draw_text(img, (cx + rr * math.cos(ang), cy + rr * math.sin(ang)), f"{h:02d}", tf, k.TEXT_3, anchor="mm")
    return peak


def hours(name: str, username, data: Mapping, avatar=None) -> bytes:
    """Personal activity clock. data: hours[24], total, night_pct, top_day, days_active."""
    H = 1440
    img = k.canvas(H)
    name = clean(name, 60) or "member"
    _head(img, 64, "activity clock · 30 days", name, avatar, handle(username))
    hrs = [max(0, int(v or 0)) for v in (data.get("hours") or [])][:24]
    hrs += [0] * (24 - len(hrs))
    box = (M, 250, W - M, 1080)
    _panel(img, box, "messages by hour")
    cx, cy = W // 2, 680
    peak = _clock(img, (cx, cy), 170, 330, hrs)
    # centre disc
    k.glow(img, (cx - 140, cy - 140, cx + 140, cy + 140), opacity=0.25, blur=34)
    k.dot(img, (cx, cy), 280, (26, 10, 14), ring=k.STROKE_REST, ring_w=1.5)
    if peak is None:
        k.draw_text(img, (cx, cy + 12), "no messages yet", k.font("medium", 28), k.TEXT_2, anchor="mm")
    else:
        k.label(img, (cx, cy - 52), "peak hour", size=15, fill=(206, 198, 201), anchor="ms")
        k.hero(img, (cx, cy + 30), f"{peak:02d}:00", 72, anchor="ms")
        k.draw_text(img, (cx, cy + 74), f"{num(hrs[peak])} msg", k.font("medium", 23), (214, 160, 172), anchor="ms")
    # tiles
    tw = (W - 2 * M - 2 * 20) / 3
    ty = 1120
    tiles = (("messages", num(data.get("total") or 0), "last 30 days"),
             ("night owl", f"{int(data.get('night_pct') or 0)}%", "between 00 and 06"),
             ("favourite day", str(data.get("top_day") or "—"), f"{int(data.get('days_active') or 0)} active days"))
    for i, (lab, val, sub) in enumerate(tiles):
        x0 = int(M + i * (tw + 20))
        k.tile(img, (x0, ty, int(x0 + tw), ty + 190), lab, val, sub=sub, focus=i == 0)
    # a one-line read of the rhythm
    if peak is not None:
        part = ("night" if peak < 6 else "morning" if peak < 12 else "afternoon" if peak < 18 else "evening")
        k.draw_text(img, (W // 2, ty + 252), f"mostly active in the {part}", k.font("medium", 26), k.TEXT_2,
                    anchor="ms")
    return k.encode(img)
