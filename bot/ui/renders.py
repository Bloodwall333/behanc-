"""Every image the bot sends (except music), one look: docs/DESIGN.md.

Each function takes plain data and returns encoded JPEG bytes. The old
renderer modules are thin adapters that call these, so handlers keep their
signatures. Built only from ``kit`` primitives and the reference timeline
rows in ``cards``; nothing here draws a second style.
"""

from __future__ import annotations

import datetime as _dt
import re
import unicodedata
from typing import Any, Mapping, Sequence

from PIL import Image

from . import cards as c
from . import kit as k

W = k.WIDTH
M = k.MARGIN
NAME_REST = c.NAME_REST
META_FOCUS = c.META_FOCUS
LINE_SOFT = (50, 24, 30)

# ------------------------------------------------------------------- helpers


def clean(value: Any, limit: int = 160) -> str:
    """Printable single-line text: drops control and bidi-override characters."""
    text = unicodedata.normalize("NFC", str(value if value is not None else ""))
    text = "".join(ch for ch in text if ch in ("\u200d", "\ufe0f") or unicodedata.category(ch) not in ("Cc", "Cf", "Cs"))
    return " ".join(text.split())[:limit]


def handle(username: Any) -> str:
    u = clean(username, 40).lstrip("@")
    return "@" + u if re.fullmatch(r"[A-Za-z0-9_]{3,32}", u or "") else ""


def num(n: Any) -> str:
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return str(n) if n not in (None, "") else "—"


def _center_text(img, cx, y, text, fnt, fill, maxw):
    k.draw_text(img, (cx, y), k.fit(text, fnt, maxw), fnt, fill, anchor="ms")


def _title(img, y, title, kicker="", right_pad=0) -> int:
    """Kicker + big lowercase title at the left margin; returns the y below."""
    if kicker:
        k.kicker(img, (M, y), kicker)
        y += 62
    else:
        y += 30
    maxw = W - 2 * M - right_pad
    f = k.fit_size(title, "bold", 56, 40, maxw)
    k.draw_text(img, (M - 2, y), k.fit(title, f, maxw), f, k.TEXT)
    return y + 44


def _rail_rows(img, rows: Sequence[Mapping], y0: int, focus_index: int | None, label: str = "RANK") -> int:
    """Reference timeline rows (cards geometry). Returns the y below the last row."""
    y = y0
    ys = []
    for i in range(len(rows)):
        if i:
            y += c.FOCUS_GAP if focus_index in (i, i - 1) else c.GAP
        ys.append(y)
        y += (c.FOCUS_H + c.LIFT) if i == focus_index else c.REST_H
    order = [i for i in range(len(rows)) if i != focus_index] + ([focus_index] if focus_index is not None else [])
    for i in order:
        e = c._entry(rows[i], i)
        if i == focus_index:
            c._focus_row(img, e, ys[i], label)
        else:
            c._rest_row(img, e, ys[i])
    return y


# ------------------------------------------------------------- ranking list

ROW_H, ROW_GAP = 112, 16
NUM_R, RAIL_X, X0, X1 = 130, 176, 220, 1152


def ranking(title: str, kicker: str, items: Sequence[Mapping], *, backdrop=None, fmt: str = "JPEG") -> bytes:
    """Top-N list on the rail. Item keys: rank, name, avatar, value, sub, ratio.

    ``sub`` + ``ratio`` add a second line with a thin accent progress bar.
    """
    items = list(items)
    head_h = 72 + 62 + 44 + 40
    height = head_h + max(1, len(items)) * (ROW_H + ROW_GAP) - ROW_GAP + 64
    img = k.canvas(height)
    if backdrop:
        k.owner_backdrop(img, backdrop, strength=0.30, reach=0.5)
    y = _title(img, 72, title, kicker) + 40
    if not items:
        k.draw_text(img, (M, y + 40), "nobody ranked yet", k.font("medium", 30), k.TEXT_2)
        return k.encode(img, fmt)
    k.rail(img, RAIL_X, y - 24, height, width=3, fade=70)
    for i, e in enumerate(items):
        y0 = y + i * (ROW_H + ROW_GAP)
        cy = y0 + ROW_H // 2
        first = i == 0
        if first:
            k.glow(img, (X0, y0, X1, y0 + ROW_H), opacity=0.30, blur=22, offset=(0, 4))
            k.pill(img, (X0, y0, X1, y0 + ROW_H), gradient=((0.0, (68, 37, 44)), (1.0, (38, 16, 20))),
                   stroke_gradient=((0.0, (240, 124, 144)), (0.5, (160, 54, 74)), (1.0, (70, 26, 34))), stroke_w=2)
            k.line(img, (RAIL_X + 14, cy, X0 + 1, cy), (196, 48, 80), 3)
            k.dot(img, (RAIL_X, cy), 34, (12, 2, 5))
            k.dot(img, (RAIL_X, cy), 24, k.ACCENT)
        else:
            k.pill(img, (X0, y0, X1, y0 + ROW_H))
            k.line(img, (RAIL_X + 11, cy, X0 + 1, cy), k.CONNECTOR, 2)
            k.dot(img, (RAIL_X, cy), 22, (10, 4, 6), ring=k.RING, ring_w=2.5)
        nf = k.font("bold", 40)
        rank = f"#{e.get('rank', i + 1)}"
        if first:
            k.text_glow(img, (NUM_R, cy + 15), rank, nf, opacity=0.55, blur=10, anchor="rs", tracking=-0.5)
        k.draw_text(img, (NUM_R, cy + 15), rank, nf, k.TEXT if i < 3 else k.NUMBER, anchor="rs", tracking=-0.5)
        d = 76
        ax = X0 + 18 + d // 2
        name = clean(e.get("name")) or "member"
        k.paste_avatar(img, (ax, cy), d, e.get("avatar"), name, shadow=first)
        tx = ax + d // 2 + 28
        value = str(e.get("value") or "")
        vf = k.font("semibold" if first else "medium", 28)
        vw = k.text_width(value, vf)
        k.draw_text(img, (X1 - 44, cy + 10), value, vf, k.TEXT if first else k.TEXT_2, anchor="rs")
        maxw = X1 - 44 - vw - 40 - tx
        name_f = k.font("bold", 33)
        sub = str(e.get("sub") or "")
        if sub:
            k.draw_text(img, (tx, cy - 4), k.fit(name, name_f, maxw), name_f, k.TEXT if first else NAME_REST)
            sf = k.font("medium", 21)
            sw = k.draw_text(img, (tx + 1, cy + 31), sub, sf, META_FOCUS if first else k.TEXT_2)
            ratio = e.get("ratio")
            bx0 = int(tx + max(sw + 18, 76))
            bx1 = int(min(tx + maxw, tx + 76 + 280))
            if bx1 - bx0 > 40:
                k.bar(img, (bx0, cy + 20, bx1, cy + 27), ratio, fill=k.ACCENT if first else k.ACCENT_DIM,
                      glow_it=first)
        else:
            k.draw_text(img, (tx, cy + 12), k.fit(name, name_f, maxw), name_f, k.TEXT if first else NAME_REST)
    return k.encode(img, fmt)


def xp_top10(rows: Sequence[Mapping], avatars: Mapping, backdrop=None) -> bytes:
    """/w: XP ranking. ``rows`` come from rankings_glass integration.prepare_xp."""
    items = []
    for i, r in enumerate(rows[:10]):
        uid = int(r.get("user_id") or 0)
        ratio = r.get("fill_ratio")
        items.append(dict(
            rank=i + 1, name=clean(r.get("name")) or handle(r.get("username")) or "deleted account", avatar=avatars.get(uid),
            value=f"{k.fmt_count(r.get('xp', 0))} xp",
            sub=f"lv {int(r.get('level') or 0)}" + (" · max" if r.get("maximum") else ""),
            ratio=1.0 if r.get("maximum") else ratio))
    return ranking("top 10", "experience", items, backdrop=backdrop)


def reps_top10(rows: Sequence[Mapping]) -> bytes:
    """/reps: reputation leaderboard."""
    items = []
    for i, r in enumerate(rows[:10]):
        name = clean(r.get("name")) or handle(r.get("username")) or "deleted account"
        pts = max(0, int(r.get("points") or 0))
        items.append(dict(rank=i + 1, name=name, avatar=r.get("avatar"), value=f"{pts} rep"))
    return ranking("reputation", "top 10", items)


# ------------------------------------------------------------------- podium

COL_W = 300


def podium(rows: Sequence[Mapping], avatars: Mapping, date_text: str = "", *, unit: str = "messages",
           backdrop=None, fmt: str = "JPEG") -> bytes:
    """/d: three capsules, #1 lifted in the middle, all standing on the rail."""
    H = 950
    img = k.canvas(H)
    if backdrop:
        k.owner_backdrop(img, backdrop, strength=0.34, reach=0.6)
    _title(img, 72, "top 3 chatters", ("today · " + date_text) if date_text else "today")
    base = 794                      # capsules stand here
    rail_y = base + 70
    cols = {2: 230, 1: 600, 3: 970}
    tall = {1: 560, 2: 486, 3: 486}
    # the horizontal rail they stand on
    strip = Image.new("L", (W, 1))
    strip.putdata([int(255 * min(1.0, min(x, W - x) / 160)) for x in range(W)])
    img.paste(k.RAIL, (0, rail_y - 1), strip.resize((W, 3), Image.NEAREST))
    for rank in (2, 3, 1):
        cx = cols[rank]
        x0, x1 = cx - COL_W // 2, cx + COL_W // 2
        y0 = base - tall[rank]
        first = rank == 1
        if first:
            k.focus_pill(img, (x0, y0, x1, base), radius=COL_W / 2, lift=12)
        else:
            k.pill(img, (x0, y0, x1, base), radius=COL_W / 2)
        # connector + timeline dot under each capsule
        lift = 12 if first else 0
        k.line(img, (cx, base + lift + 2, cx, rail_y - 14), (196, 48, 80) if first else k.CONNECTOR, 3 if first else 2)
        if first:
            k.dot(img, (cx, rail_y), 44, (12, 2, 5))
            c._focus_dot(img, (cx, rail_y))
        else:
            k.dot(img, (cx, rail_y), 26, (10, 4, 6), ring=k.RING, ring_w=2.5)
        row = rows[rank - 1] if rank - 1 < len(rows) else None
        d = 178 if first else 150
        acy = y0 + COL_W // 2
        if row is None:
            k.dot(img, (cx, acy), d, (28, 12, 16), ring=k.STROKE_REST, ring_w=1.5)
            _center_text(img, cx, acy + 12, "—", k.font("bold", 40), k.TEXT_3, 200)
            _center_text(img, cx, base - 48, f"#{rank}", k.font("bold", 56), k.TEXT_3, 200)
            continue
        uid = int(row.get("user_id") or 0)
        name = clean(row.get("name")) or handle(row.get("username")) or "deleted account"
        if first:
            k.ring_avatar(img, (cx, acy), d, avatars.get(uid), name)
        else:
            k.paste_avatar(img, (cx, acy), d, avatars.get(uid), name, shadow=True)
        ny = acy + d // 2 + 64
        h = handle(row.get("username"))
        nf = k.fit_size(name, "bold", 36 if first else 32, 24, COL_W - 56)
        _center_text(img, cx, ny + (0 if h else 30), name, nf, k.TEXT if first else NAME_REST, COL_W - 56)
        if h:
            _center_text(img, cx, ny + 34, h, k.font("medium", 21), k.TEXT_3, COL_W - 70)
        count = f"{num(row.get('messages', 0))} {unit}"
        _center_text(img, cx, ny + 76, count, k.font("medium", 25), META_FOCUS if first else k.TEXT_2, COL_W - 60)
        rf = k.font("bold", 72 if first else 56)
        ry = base - (58 if first else 50)
        if first:
            k.hero(img, (cx, ry), "#1", 72, anchor="ms")
        else:
            k.draw_text(img, (cx, ry), f"#{rank}", rf, k.NUMBER, anchor="ms", tracking=-1)
    return k.encode(img, fmt)


# --------------------------------------------------------------- group stats


def _avg_per_day(total, first_at) -> str:
    try:
        days = max(1, int((_dt.datetime.now(_dt.timezone.utc).timestamp() - float(first_at)) // 86400) + 1)
        return f"avg {k.fmt_count(int(total) // days)} a day"
    except (TypeError, ValueError, OverflowError):
        return ""


def _date(ts) -> str:
    try:
        d = _dt.datetime.fromtimestamp(float(ts), _dt.timezone.utc)
        return f"{d.day} {d:%b %Y}".lower()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def group_messages(group_name, total, first_at, top=(), group_photo=None, member_photos=()) -> bytes:
    """/gc: group hero (avatar, name, total in the focus pill) + top chatters on the rail."""
    top = list(top or [])[:3]
    rows_h = (len(top) * c.REST_H + max(0, len(top) - 1) * c.GAP) if top else 0
    H = 520 + (rows_h + 120 if top else 0)
    img = k.canvas(H)
    name = clean(group_name) or "group"
    # identity
    k.ring_avatar(img, (M + 8 + 66, 72 + 66), 132, group_photo, name)
    tx = M + 8 + 132 + 44
    k.kicker(img, (tx, 112), "group messages")
    nf = k.fit_size(name, "bold", 52, 36, W - M - tx)
    k.draw_text(img, (tx - 2, 172), k.fit(name, nf, W - M - tx), nf, k.TEXT)
    # hero pill
    y0, y1 = 262, 452
    k.focus_pill(img, (M, y0, W - M, y1), radius=64, lift=12)
    k.label(img, (M + 64, y0 + 60), "total messages", size=17, fill=(206, 198, 201))
    k.hero(img, (M + 58, y0 + 158), num(total), 92)
    since = _date(first_at)
    rx = W - M - 64
    if since:
        k.label(img, (rx, y0 + 60), "since", size=17, fill=(206, 198, 201), anchor="rs")
        k.draw_text(img, (rx, y0 + 104), since, k.font("semibold", 32), k.TEXT, anchor="rs")
    avg = _avg_per_day(total, first_at)
    if avg:
        k.draw_text(img, (rx, y0 + 150), avg, k.font("medium", 26), META_FOCUS, anchor="rs")
    if top:
        ry = 452 + 12 + 70
        k.label(img, (M, ry - 26), "top chatters", size=16)
        k.rail(img, c.RAIL_X, ry - 10, H, width=4, fade=60)
        rows = []
        for i, e in enumerate(top):
            rows.append(dict(rank=i + 1, name=clean(e.get("name")) or handle(e.get("username")) or "member",
                             value=e.get("messages", 0),
                             avatar=member_photos[i] if i < len(member_photos) else None))
        _rail_rows(img, rows, ry + 10, None)
    return k.encode(img)


def daily_messages(group_name, observed, end_local, note="", photo=None) -> bytes:
    """/msg: today's count, centred, over a 24 h rail that fills until now."""
    H = 900
    img = k.canvas(H)
    cx = W // 2
    name = clean(group_name) or "group"
    k.ring_avatar(img, (cx, 150), 150, photo, name)
    nf = k.fit_size(name, "bold", 44, 30, W - 2 * M - 80)
    _center_text(img, cx, 300, name, nf, k.TEXT, W - 2 * M - 80)
    lw = k.kicker(img, (cx, 356), "messages today", anchor="ms")
    del lw
    text = num(observed) if observed is not None else "—"
    k.hero(img, (cx, 520), text, 150, anchor="ms", glow_opacity=0.6)
    if observed is None:
        _center_text(img, cx, 580, "no verified data yet", k.font("medium", 28), k.TEXT_2, 800)
    # the day rail
    x0, x1, ry = 140, W - 140, 690
    try:
        mins = end_local.hour * 60 + end_local.minute
        clock = end_local.strftime("%H:%M")
    except AttributeError:
        mins, clock = 0, "--:--"
    frac = max(0.0, min(1.0, mins / 1440))
    k.bar(img, (x0, ry - 3, x1, ry + 3), frac)
    for i in range(5):
        tx = x0 + (x1 - x0) * i / 4
        if tx > x0 + (x1 - x0) * frac + 12:
            k.dot(img, (tx, ry), 16, (10, 4, 6), ring=k.RING, ring_w=2)
    nx = x0 + (x1 - x0) * frac
    k.glow(img, (nx - 14, ry - 14, nx + 14, ry + 14), opacity=0.7, blur=14)
    k.dot(img, (nx, ry), 34, (12, 2, 5))
    c._focus_dot(img, (nx, ry))
    # time pill above the dot
    tf = k.font("semibold", 24)
    tw = k.text_width(clock, tf) + 40
    px = max(x0 - 20, min(x1 + 20 - tw, nx - tw / 2))
    k.pill(img, (px, ry - 80, px + tw, ry - 36), gradient=((0.0, (66, 36, 43)), (1.0, (38, 16, 20))),
           stroke=(110, 46, 60), stroke_w=1.5)
    k.draw_text(img, (px + tw / 2, ry - 49), clock, tf, k.TEXT, anchor="ms")
    mf = k.font("medium", 22)
    k.draw_text(img, (x0, ry + 50), "00:00", mf, k.TEXT_3, anchor="ms")
    k.draw_text(img, (x1, ry + 50), "24:00", mf, k.TEXT_3, anchor="ms")
    if note:
        nfnt = k.font("regular", 21)
        _center_text(img, cx, H - 60, clean(note, 200).lower(), nfnt, k.TEXT_3, W - 2 * M)
    return k.encode(img)


# ---------------------------------------------------------- member in rank


def member_rank(name, username, stats: Mapping, progress, portrait=None, neighbors=(None, None),
                neighbor_photos=(None, None)) -> bytes:
    """/im: the reference window (above · focus · below) + three stat tiles."""
    rows, focus = [], 0
    above = neighbors[0] if len(neighbors) > 0 else None
    below = neighbors[1] if len(neighbors) > 1 else None
    if above:
        rows.append(dict(rank=above.get("rank", "?"), name=clean(above.get("name")) or handle(above.get("username")) or "member",
                         value=above.get("messages", 0), avatar=neighbor_photos[0] if neighbor_photos else None))
    focus = len(rows)
    meta = f"{k.fmt_count(stats.get('total', 0))} msg"
    h = handle(username)
    rows.append(dict(rank=stats.get("rank") or "—", name=clean(name) or "member",
                     meta=meta + (f"  ·  {h}" if h else ""), avatar=portrait))
    if below:
        rows.append(dict(rank=below.get("rank", "?"), name=clean(below.get("name")) or handle(below.get("username")) or "member",
                         value=below.get("messages", 0),
                         avatar=neighbor_photos[1] if len(neighbor_photos) > 1 else None))
    top = 150
    body = sum((c.FOCUS_H + c.LIFT) if i == focus else c.REST_H for i in range(len(rows))) + \
        sum(c.FOCUS_GAP if focus in (i, i - 1) else c.GAP for i in range(1, len(rows)))
    tiles_y = top + body + 56
    H = tiles_y + 156 + 56
    img = k.canvas(H)
    k.kicker(img, (M, 82), "member stats")
    k.rail(img, c.RAIL_X, 110, tiles_y - 24, width=4, fade=70)
    _rail_rows(img, rows, top, focus)
    # tiles
    pct = None if progress is None else max(0.0, min(100.0, float(progress)))
    tw = (W - 2 * M - 2 * 20) / 3
    vals = [("today", num(stats.get("today", 0)), "messages"),
            ("today's rank", f"#{stats['today_rank']}" if stats.get("today_rank") else "—", "by messages today"),
            ("level progress", "—" if pct is None else f"{pct:.1f}%", "")]
    for i, (lab, val, sub) in enumerate(vals):
        x0 = int(M + i * (tw + 20))
        x1 = int(x0 + tw)
        k.tile(img, (x0, tiles_y, x1, tiles_y + 156), lab, val, sub=sub)
        if i == 2:
            k.bar(img, (x0 + 34, tiles_y + 120, x1 - 34, tiles_y + 126), None if pct is None else pct / 100)
    return k.encode(img)


def levelup(profile: Mapping, avatar=None, above=None, above_avatar=None, below=None, below_avatar=None,
            background_cover=None) -> bytes:
    """Level-up notice: header with the glowing level, then the member's rank window."""
    level = int(profile.get("level") or 0)
    name = clean(profile.get("name")) or "member"

    def row(d, av, me=False):
        lv = int(d.get("level") or 0)
        meta = f"level {lv}  ·  {k.fmt_count(d.get('xp', 0))} xp"
        return dict(rank=d.get("rank") or "—", name=clean(d.get("name")) or handle(d.get("username")) or "member",
                    meta=meta, avatar=av)

    rows = []
    if above:
        rows.append(row(above, above_avatar))
    focus = len(rows)
    rows.append(row(profile, avatar, True))
    if below:
        rows.append(row(below, below_avatar))
    top = 300
    body = sum((c.FOCUS_H + c.LIFT) if i == focus else c.REST_H for i in range(len(rows))) + \
        sum(c.FOCUS_GAP if focus in (i, i - 1) else c.GAP for i in range(1, len(rows)))
    bar_y = top + body + 64
    H = bar_y + 150
    img = k.canvas(H)
    if background_cover:
        k.owner_backdrop(img, background_cover, strength=0.36, reach=0.55)
    # header: name + glowing level on the right
    k.kicker(img, (M, 82), "level up")
    lv = str(level)
    rf = k.font("bold", 120)
    lw = k.text_width(lv, rf, -4) + 24
    tf = k.fit_size(name, "bold", 56, 38, W - 2 * M - lw - 40)
    k.draw_text(img, (M - 2, 162), k.fit(name, tf, W - 2 * M - lw - 40), tf, k.TEXT)
    k.draw_text(img, (M, 214), f"reached level {level}", k.font("medium", 30), k.TEXT_2)
    k.label(img, (W - M + 2, 82), "level", size=19, fill=(206, 198, 201), anchor="rs")
    k.hero(img, (W - M, 214), lv, 120, anchor="rs", glow_opacity=0.65, tracking=-4)
    k.rail(img, c.RAIL_X, top - 40, bar_y - 30, width=4, fade=60)
    _rail_rows(img, rows, top, focus)
    # progress to next level
    start, nxt, xp = profile.get("xp_start"), profile.get("xp_next"), profile.get("xp", 0)
    try:
        frac = (int(xp) - int(start)) / max(1, int(nxt) - int(start))
        left = f"{num(max(0, int(nxt) - int(xp)))} xp to level {level + 1}"
    except (TypeError, ValueError):
        frac, left = None, ""
    k.label(img, (M, bar_y), "next level", size=16)
    if left:
        k.draw_text(img, (W - M, bar_y), left, k.font("medium", 24), k.TEXT_2, anchor="rs")
    k.bar(img, (M, bar_y + 30, W - M, bar_y + 40), frac)
    return k.encode(img)


# ------------------------------------------------------------- stat cards


def _identity_header(img, name, avatar, kicker, sub="", rank=None, of=None) -> None:
    d = 168
    cx, cy = M + 8 + d // 2, 70 + d // 2
    k.ring_avatar(img, (cx, cy), d, avatar, name)
    tx = cx + d // 2 + 44
    right = W - M
    rank_w = 0
    if rank not in (None, ""):
        t = f"#{rank}"
        rank_w = k.text_width(t, k.font("bold", 96), -3) + 40
        k.label(img, (right + 4, cy - 46), "rank", size=18, fill=(206, 198, 201), anchor="rs")
        k.hero(img, (right, cy + 40), t, 96, anchor="rs", tracking=-3)
        if of:
            k.draw_text(img, (right, cy + 82), f"of {of}", k.font("medium", 24), k.TEXT_2, anchor="rs")
    k.kicker(img, (tx, cy - 40), kicker)
    maxw = right - tx - rank_w
    nf = k.fit_size(name, "bold", 54, 36, maxw)
    k.draw_text(img, (tx - 2, cy + 22), k.fit(name, nf, maxw), nf, k.TEXT)
    if sub:
        k.draw_text(img, (tx, cy + 64), k.fit(sub, k.font("medium", 26), maxw), k.font("medium", 26), k.TEXT_2)


def call_or_quiz(mode: str, p: Mapping, avatar=None) -> bytes:
    """/cw and /qw: identity + rank hero, then tiles (quiz adds an accuracy bar)."""
    if mode not in ("call", "quiz"):
        raise ValueError("Unsupported panel")
    name = clean(p.get("display_name")) or "member"
    rank = p.get("rank")
    pop = p.get("population")
    if mode == "call":
        H = 690
        img = k.canvas(H)
        _identity_header(img, name, avatar, "voice calls", "time spent in group calls", rank, pop)
        y = 330
        k.tile(img, (M, y, W - M, y + 156), "total time in call", str(p.get("hours_text") or "no verified data"),
               value_size=60, focus=True)
        y += 156 + 20
        half = (W - 2 * M - 20) // 2
        k.tile(img, (M, y, M + half, y + 140), "most active days", str(p.get("days_text") or "none observed"), value_size=36)
        k.tile(img, (M + half + 20, y, W - M, y + 140), "last seen in call", str(p.get("last_seen_text") or "never"),
               value_size=36)
        return k.encode(img)
    H = 720
    img = k.canvas(H)
    _identity_header(img, name, avatar, "quiz", "answers in group quizzes", rank, pop)
    correct, wrong = int(p.get("correct") or 0), int(p.get("incorrect") or 0)
    total = int(p.get("answered") or (correct + wrong))
    acc = str(p.get("accuracy_text") or "—")
    y0, y1 = 330, 500
    k.focus_pill(img, (M, y0, W - M, y1), radius=56, lift=10)
    k.label(img, (M + 56, y0 + 56), "accuracy", size=17, fill=(206, 198, 201))
    k.hero(img, (M + 52, y0 + 136), acc, 72)
    bx0 = M + 420
    k.bar(img, (bx0, y0 + 92, W - M - 56, y0 + 102), (correct / total) if total else None, track=(84, 38, 48))
    mf = k.font("medium", 24)
    k.draw_text(img, (bx0, y0 + 64), f"{num(correct)} correct", mf, META_FOCUS)
    k.draw_text(img, (W - M - 56, y0 + 64), f"{num(wrong)} wrong", mf, k.TEXT_2, anchor="rs")
    y = y1 + 10 + 30
    half = (W - 2 * M - 20) // 2
    k.tile(img, (M, y, M + half, y + 140), "answered", num(total), sub="questions")
    k.tile(img, (M + half + 20, y, W - M, y + 140), "players ranked", num(pop) if pop else "—", sub="in this group")
    return k.encode(img)


def activity(group_name, total_today, target_name, username=None, avatar=None, group_avatar=None,
             goal=100, backdrop=None) -> bytes:
    """/actv: progress ring of the current 'cycle' toward the daily goal."""
    today = max(0, int(total_today or 0))
    goal = max(1, int(goal or 100))
    if today == 0:
        pct, left, cycle, within = 0.0, goal, 1, 0
    else:
        cycle = (today - 1) // goal + 1
        within = (today - 1) % goal + 1
        pct, left = 100.0 * within / goal, goal - within
    H = 660
    img = k.canvas(H)
    if backdrop:
        k.owner_backdrop(img, backdrop, strength=0.3, reach=0.6)
    gname = clean(group_name) or "group"
    # group chip
    k.paste_avatar(img, (M + 22, 70), 44, group_avatar, gname)
    gf = k.font("semibold", 24)
    k.draw_text(img, (M + 58, 79), k.fit(gname, gf, 560), gf, k.TEXT_2)
    # ring
    cx, cy, d = 312, 380, 420
    k.dot(img, (cx, cy), d - 70, (24, 10, 13))
    k.ring(img, (cx, cy), d, pct / 100, width=26)
    k.hero(img, (cx, cy + 30), f"{pct:.0f}%", 104, anchor="ms", glow_opacity=0.5)
    k.label(img, (cx, cy + 82), f"cycle {cycle}", size=18, fill=(206, 198, 201), anchor="ms")
    # member + tiles
    tx = 610
    name = clean(target_name) or "member"
    k.paste_avatar(img, (tx + 48, 214), 96, avatar, name, shadow=True)
    nx = tx + 96 + 28
    nf = k.fit_size(name, "bold", 44, 30, W - M - nx)
    k.draw_text(img, (nx, 214 + 4), k.fit(name, nf, W - M - nx), nf, k.TEXT)
    h = handle(username)
    k.draw_text(img, (nx + 1, 214 + 42), h or "no public username", k.font("medium", 24), k.TEXT_2)
    tw = (W - M - tx - 20) // 2
    k.tile(img, (tx, 318, tx + tw, 474), "today", num(today), sub="messages", focus=True)
    k.tile(img, (tx + tw + 20, 318, W - M, 474), "to next cycle", num(left), sub=f"{within} / {goal}")
    done = today // goal
    k.draw_text(img, (tx + 4, 540), f"{num(today)} today  ·  {done} cycle{'' if done == 1 else 's'} complete",
                k.font("medium", 24), k.TEXT_2)
    return k.encode(img)


# --------------------------------------------------------------------- pair

VERDICTS = ((90, "written in the stars"), (75, "a rare match"), (60, "real chemistry"), (45, "worth a try"),
            (30, "just friends"), (15, "awkward silence"), (0, "not this lifetime"))


def ship(left, right, avatar_left=None, avatar_right=None, percent=None, backdrop=None) -> bytes:
    """/ship: two portraits joined by the rail, the score glowing in the middle pill."""
    if percent is None:
        raise ValueError("compatibility score missing; cannot fabricate a result")
    score = int(percent)
    if not 0 <= score <= 100:
        raise ValueError("compatibility score outside 0..100")
    H = 640
    img = k.canvas(H)
    if backdrop:
        k.owner_backdrop(img, backdrop, strength=0.3, reach=0.7)
    k.kicker(img, (W // 2, 92), "compatibility", anchor="ms")
    cy = 300
    lx, rx, d = 210, W - 210, 220
    # the rail joins both portraits through the score; it lights up with the score
    px0, px1 = 430, W - 430
    hot = score >= 50
    col = k.ACCENT if hot else k.RAIL
    for a, b in ((lx + d // 2 + 10, px0), (px1, rx - d // 2 - 10)):
        if hot:
            k.glow(img, (a, cy - 2, b, cy + 2), opacity=0.5, blur=10)
        k.line(img, (a, cy, b, cy), col, 4)
    for x in (lx + d // 2 + 30, rx - d // 2 - 30):
        if hot:
            k.dot(img, (x, cy), 24, (12, 2, 5))
            k.dot(img, (x, cy), 14, k.ACCENT)
        else:
            k.dot(img, (x, cy), 22, (10, 4, 6), ring=k.RING, ring_w=2.5)
    k.focus_pill(img, (px0, cy - 84, px1, cy + 84), lift=12)
    k.hero(img, (W // 2, cy + 36), f"{score}%", 104, anchor="ms", glow_opacity=0.6)
    for x, nm, av in ((lx, left, avatar_left), (rx, right, avatar_right)):
        nm = clean(nm) or "member"
        k.ring_avatar(img, (x, cy), d, av, nm, glow_it=False)
        nf = k.fit_size(nm, "bold", 34, 24, 340)
        _center_text(img, x, cy + d // 2 + 64, nm, nf, k.TEXT, 340)
    verdict = next(v for t, v in VERDICTS if score >= t)
    _center_text(img, W // 2, cy + 160, verdict, k.font("medium", 30), META_FOCUS, 520)
    k.bar(img, (W // 2 - 180, cy + 214, W // 2 + 180, cy + 222), score / 100)
    return k.encode(img)


# ------------------------------------------------------------------ profile


def profile(name, username=None, bio=None, avatar=None) -> bytes:
    """/profile: the member, quietly. No imitation of Telegram's own screens."""
    name = clean(name) or "member"
    h = handle(username)
    bio = " ".join(clean(bio, 400).split()) if bio else ""
    bf = k.font("regular", 32)
    lines = k.wrap(bio, bf, W - 2 * M - 2 * 52, max_lines=6) if bio else []
    panel_h = (2 * 44 + 40 + 48 * len(lines)) if lines else 0
    H = 400 + (panel_h + 48 if lines else 0)
    img = k.canvas(H)
    d = 240
    cx, cy = M + 12 + d // 2, 72 + d // 2
    k.ring_avatar(img, (cx, cy), d, avatar, name)
    tx = cx + d // 2 + 52
    maxw = W - M - tx
    k.kicker(img, (tx, cy - 56), "profile")
    nf = k.fit_size(name, "bold", 64, 40, maxw)
    k.draw_text(img, (tx - 2, cy + 16), k.fit(name, nf, maxw), nf, k.TEXT)
    k.draw_text(img, (tx, cy + 66), k.fit(h or "no public username", k.font("medium", 30), maxw),
                k.font("medium", 30), META_FOCUS if h else k.TEXT_3)
    if lines:
        y0 = 384
        k.pill(img, (M, y0, W - M, y0 + panel_h), radius=44)
        k.label(img, (M + 52, y0 + 58), "bio", size=16)
        ty = y0 + 58 + 54
        for ln in lines:
            k.draw_text(img, (M + 52, ty), ln, bf, (226, 216, 219))
            ty += 48
    return k.encode(img)


# ------------------------------------------------------------------- quotes


def _wrap_fit(text, max_w, sizes, max_lines, weight="medium"):
    for s in sizes:
        f = k.font(weight, s)
        lines = k.wrap(text, f, max_w, max_lines=99)
        if len(lines) <= max_lines:
            return lines, f, s
    f = k.font(weight, sizes[-1])
    return k.wrap(text, f, max_w, max_lines=max_lines), f, sizes[-1]


def quote(text, author, username=None, avatar=None) -> bytes:
    """q: big quiet typography, the author signed under a short accent rule."""
    body = " ".join(clean(text, 700).split()) if text else ""
    if not body:
        raise ValueError("reply to a text message with q")
    rx = M + 40                       # the quote hangs from the rail; the author is its node
    x0 = rx + 76
    maxw = W - M - x0 - 20
    lines, f, s = _wrap_fit(body, maxw, (54, 48, 42, 38, 34, 30), 9)
    step = int(s * 1.32)
    top = 96
    text_h = step * len(lines)
    ay = top + text_h + 110             # author row centre
    H = ay + 110
    img = k.canvas(H)
    k.rail(img, rx, top - 40, ay, width=4, fade=50)
    k.glow(img, (rx - 10, top + 6, rx + 10, top + 26), opacity=0.7, blur=12)
    k.dot(img, (rx, top + 16), 34, (12, 2, 5))
    c._focus_dot(img, (rx, top + 16))
    y = top + s
    for ln in lines:
        k.draw_text(img, (x0, y), ln, f, k.TEXT)
        y += step
    name = clean(author) or "member"
    k.ring_avatar(img, (rx, ay), 72, avatar, name, glow_it=False)
    k.draw_text(img, (x0, ay - 2), k.fit(name, k.font("bold", 32), W - M - x0), k.font("bold", 32), k.TEXT)
    h = handle(username)
    k.draw_text(img, (x0 + 1, ay + 34), h or "quoted in the group", k.font("medium", 24), k.TEXT_2)
    return k.encode(img)


def philosophy(text, author, backdrop=None) -> bytes:
    """Scheduled philosophy: centred type on a vertical rail, no photographs."""
    body = " ".join(clean(text, 900).split())
    if not body:
        raise ValueError("philosophy text missing")
    maxw = W - 2 * M - 120
    lines, f, s = _wrap_fit(body, maxw, (56, 50, 44, 40, 36, 32), 9, weight="medium")
    step = int(s * 1.34)
    top = 190
    H = top + step * len(lines) + 260
    img = k.canvas(H)
    if backdrop:
        k.owner_backdrop(img, backdrop, strength=0.38, reach=0.75)
    cx = W // 2
    k.kicker(img, (cx, 96), "philosophy", anchor="ms")
    k.rail(img, cx, 120, top - 14, width=3, fade=14)
    y = top + s
    for ln in lines:
        k.draw_text(img, (cx, y), ln, f, k.TEXT, anchor="ms")
        y += step
    ry = y + 34
    k.rail(img, cx, ry - 34, ry + 40, width=3, fade=14)
    k.dot(img, (cx, ry + 56), 30, (12, 2, 5))
    c._focus_dot(img, (cx, ry + 56))
    a = clean(author) or "unknown author"
    af = k.font("semibold", 30)
    _center_text(img, cx, ry + 130, a, af, META_FOCUS, W - 2 * M)
    return k.encode(img)


# --------------------------------------------------------------------- quiz

TIERS = {"easy": "easy", "medium": "medium", "hard": "hard"}


def quiz_visual(question, category, difficulty, visual: Mapping) -> bytes:
    """Visual quiz stimulus: question, then the chart / table / passage in a glass panel."""
    if not isinstance(visual, Mapping):
        raise ValueError("Visual stimulus not supplied for this question")
    kind = visual.get("kind")
    qx, qmax = M, W - 2 * M
    qlines, qf, qs = _wrap_fit(clean(question, 600), qmax, (40, 36, 32, 28), 5, weight="semibold")
    qstep = int(qs * 1.3)
    title = clean(visual.get("title") or "read the data", 80)
    subtitle = clean(visual.get("subtitle") or "", 220)
    sub_lines = k.wrap(subtitle, k.font("regular", 24), W - 2 * M - 104, max_lines=2) if subtitle else []
    # body height per kind
    if kind == "bar":
        bars = list(visual.get("bars") or [])
        if not 2 <= len(bars) <= 6:
            raise ValueError("bad graph bar count")
        vals = [float(v) for _, v in bars]
        if any(v < 0 for v in vals) or max(vals) <= 0:
            raise ValueError("bad graph values")
        body_h = 380
    elif kind == "table":
        cols = list(visual.get("columns") or [])
        trows = list(visual.get("rows") or [])
        if not 2 <= len(cols) <= 4 or not 1 <= len(trows) <= 6:
            raise ValueError("invalid table")
        body_h = 64 + 64 * len(trows)
    elif kind == "passage":
        pf = k.font("regular", 28)
        paras = [k.wrap(clean(p, 600), pf, W - 2 * M - 104, max_lines=4) for p in (visual.get("paragraphs") or [])[:3]]
        body_h = sum(40 * len(p) + 18 for p in paras) or 60
    elif kind == "sequence":
        seq = [clean(x, 90) for x in (visual.get("lines") or [])[:4]]
        body_h = 96 * max(1, len(seq))
    else:
        body_h = 120
    head = 72 + 62
    q_h = qstep * len(qlines)
    panel_top = head + q_h + 50
    panel_h = 52 + 40 + 34 * len(sub_lines) + 30 + body_h + 44
    H = panel_top + panel_h + 56
    img = k.canvas(H)
    tier = TIERS.get(str(difficulty), "quiz")
    cat = clean(category, 48)
    k.kicker(img, (M, 72), f"quiz  ·  {cat}" if cat else "quiz")
    tf = k.font("semibold", 17)
    tw = k.text_width(tier.upper(), tf, 3.4) + 44
    k.pill(img, (W - M - tw, 44, W - M, 84), fill=(40, 16, 21), stroke=(110, 46, 60), stroke_w=1.5)
    k.label(img, (W - M - tw / 2, 70), tier, size=17, fill=META_FOCUS, anchor="ms")
    y = head + qs * 0.2
    for ln in qlines:
        y += qstep
        k.draw_text(img, (qx, y - qstep + qs), ln, qf, k.TEXT)
    # panel
    x0, x1 = M, W - M
    k.pill(img, (x0, panel_top, x1, panel_top + panel_h), radius=44)
    ix, iw = x0 + 52, x1 - x0 - 104
    yy = panel_top + 52 + 26
    k.draw_text(img, (ix, yy), k.fit(title, k.font("bold", 32), iw), k.font("bold", 32), k.TEXT)
    yy += 14
    for ln in sub_lines:
        yy += 34
        k.draw_text(img, (ix, yy), ln, k.font("regular", 24), k.TEXT_2)
    yy += 40
    if kind == "bar":
        top_v = max(vals)
        n = len(bars)
        base = yy + body_h - 56
        k.line(img, (ix, base + 1, ix + iw, base + 1), k.RAIL, 2)
        cell = iw / n
        bw = min(72, int(cell * 0.4))
        for i, (lab, v) in enumerate(bars):
            bcx = ix + cell * (i + 0.5)
            bh = max(bw, int((body_h - 120) * float(v) / top_v))
            k.pill(img, (bcx - bw / 2, base - bh, bcx + bw / 2, base), radius=bw / 2,
                   gradient=((0.0, (96, 46, 56)), (1.0, (46, 18, 24))), stroke=(120, 52, 66), stroke_w=1.5)
            vtxt = f"{float(v):g}"
            k.draw_text(img, (bcx, base - bh - 18), vtxt, k.font("bold", 28), k.TEXT, anchor="ms")
            k.draw_text(img, (bcx, base + 40), k.fit(clean(lab, 24), k.font("medium", 22), cell - 12),
                        k.font("medium", 22), k.TEXT_2, anchor="ms")
    elif kind == "table":
        cw = iw / len(cols)
        for j, hd in enumerate(cols):
            k.label(img, (ix + j * cw, yy + 26), k.fit(clean(hd, 30).upper(), k.font("semibold", 16), cw - 20, 3.2), size=16)
        ry = yy + 64
        vf = k.font("medium", 26)
        for r in trows:
            k.line(img, (ix, ry - 6, ix + iw, ry - 6), LINE_SOFT, 1)
            for j, v in enumerate(list(r)[: len(cols)]):
                k.draw_text(img, (ix + j * cw, ry + 38), k.fit(clean(v, 40), vf, cw - 20), vf,
                            k.TEXT if j == 0 else (226, 216, 219))
            ry += 64
    elif kind == "passage":
        pf = k.font("regular", 28)
        for p in paras:
            for ln in p:
                yy += 40
                k.draw_text(img, (ix, yy), ln, pf, (226, 216, 219))
            yy += 18
    elif kind == "sequence":
        rx = ix + 20
        k.rail(img, rx, yy, yy + body_h, width=3, fade=30)
        for i, ln in enumerate(seq or ["—"]):
            cy = yy + 48 + i * 96
            k.dot(img, (rx, cy), 22, (10, 4, 6), ring=k.RING, ring_w=2.5)
            k.line(img, (rx + 11, cy, rx + 44, cy), k.CONNECTOR, 2)
            k.pill(img, (rx + 44, cy - 38, ix + iw, cy + 38))
            k.draw_text(img, (rx + 76, cy + 11), k.fit(ln, k.font("semibold", 30), iw - 120), k.font("semibold", 30), k.TEXT)
    else:
        k.draw_text(img, (ix, yy + 40), "compare the options and pick the one the statement supports.",
                    k.font("regular", 26), k.TEXT_2)
    return k.encode(img)


# --------------------------------------------------------------- brand / info


def _wordmark(img, cx, y, size=132):
    k.hero(img, (cx, y), "behanc", size, anchor="ms", glow_opacity=0.35, tracking=-size * 0.04)


def hub() -> bytes:
    """Bot mention hub: wordmark over the rail with its three areas."""
    H = 520
    img = k.canvas(H)
    cx = W // 2
    k.kicker(img, (cx, 96), "community bot", anchor="ms")
    _wordmark(img, cx, 250)
    ry = 360
    strip = Image.new("L", (W, 1))
    strip.putdata([int(255 * min(1.0, min(x - 150, W - 150 - x) / 120)) if 150 < x < W - 150 else 0 for x in range(W)])
    img.paste(k.RAIL, (0, ry - 1), strip.resize((W, 3), Image.NEAREST))
    for i, word in enumerate(("cognitive", "media", "community")):
        x = 300 + i * 300
        if i == 1:
            k.dot(img, (x, ry), 34, (12, 2, 5))
            c._focus_dot(img, (x, ry))
        else:
            k.dot(img, (x, ry), 22, (10, 4, 6), ring=k.RING, ring_w=2.5)
        k.draw_text(img, (x, ry + 64), word, k.font("semibold", 28), k.TEXT if i == 1 else k.TEXT_2, anchor="ms")
    return k.encode(img)


def welcome() -> bytes:
    """Static opening image (assets/welcome.jpg)."""
    H = 760
    img = k.canvas(H)
    cx = W // 2
    k.kicker(img, (cx, 150), "welcome", anchor="ms")
    _wordmark(img, cx, 330, 160)
    k.draw_text(img, (cx, 410), "rankings · quizzes · tools for your group", k.font("medium", 30), k.TEXT_2,
                anchor="ms")
    y0 = 500
    k.focus_pill(img, (cx - 260, y0, cx + 260, y0 + 110), lift=10)
    k.draw_text(img, (cx, y0 + 68), "mention the bot to start", k.font("semibold", 32), k.TEXT, anchor="ms")
    return k.encode(img)


def integrity(data: Mapping) -> bytes:
    """/integrity (admins): status + four counters."""
    good = bool(data.get("aggregate_match") and data.get("incremental_match"))
    drift = sum(int(data.get(key) or 0) for key in ("user_drift", "daily_drift", "missing_seen")) + \
        abs(int(data.get("seen_drift") or 0)) + abs(int(data.get("group_drift") or 0))
    H = 760
    img = k.canvas(H)
    _title(img, 72, "group integrity", "admin")
    sy = 250
    if good:
        k.dot(img, (M + 12, sy - 9), 22, (10, 4, 6), ring=k.RING, ring_w=2.5)
        k.draw_text(img, (M + 40, sy), "checks aligned", k.font("semibold", 28), k.TEXT_2)
    else:
        k.glow(img, (M + 3, sy - 18, M + 21, sy), opacity=0.7, blur=10)
        k.dot(img, (M + 12, sy - 9), 26, (12, 2, 5))
        k.dot(img, (M + 12, sy - 9), 16, k.ACCENT)
        k.draw_text(img, (M + 40, sy), "review required", k.font("semibold", 28), k.TEXT)
    tiles = (("observed messages", num(data.get("seen", 0))), ("recorded today", num(data.get("today", 0))),
             ("new evidenced events", num(data.get("evidenced", 0))), ("counter drift", num(drift)))
    tw = (W - 2 * M - 20) // 2
    for i, (lab, val) in enumerate(tiles):
        r, col = divmod(i, 2)
        x0 = M + col * (tw + 20)
        y0 = 300 + r * 176
        k.tile(img, (x0, y0, x0 + tw, y0 + 156), lab, val, value_size=52, focus=(i == 3 and drift > 0))
    k.draw_text(img, (M, 690), "historic baseline retained  ·  read-only checks  ·  no counter reset",
                k.font("medium", 22), k.TEXT_3)
    return k.encode(img)


def warm() -> None:
    """Prime fonts, masks and backgrounds (cheap; call once at startup)."""
    for s in (17, 22, 24, 26, 28, 30, 32, 33, 34, 36, 40, 44, 56):
        k.font("bold", s)
        k.font("medium", s)
    hub()
