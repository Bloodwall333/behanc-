"""/css: top-10 chess rating card (kit style, chessboard silhouette backdrop)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from . import cards as c
from . import kit as k

W = k.WIDTH
NUM_RIGHT, RAIL_X, X0, X1 = 130, 176, 220, 1152
ROW_H, GAP = 112, 16
_GLYPH_FONTS = ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "/usr/share/fonts/TTF/DejaVuSans.ttf",
                "/data/data/com.termux/files/usr/share/fonts/TTF/DejaVuSans.ttf")


def _find(a, b):
    """Perspective coefficients mapping output quad ``a`` back to source quad ``b``."""
    import numpy as np  # noqa: PLC0415
    m = []
    for (x, y), (u, v) in zip(a, b):
        m.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        m.append([0, 0, 0, x, y, 1, -v * x, -v * y])
    return np.linalg.solve(np.array(m, float), np.array(b, float).reshape(8)).tolist()


@lru_cache(maxsize=4)
def _board(h: int) -> Image.Image:
    """Alpha mask: tilted 8x8 board receding toward the top right, plus a knight."""
    q = 2  # composed at half size, upscaled once (it is soft anyway)
    sw, sh = W // q, h // q
    n, cell = 8, 64
    flat = Image.new("L", (n * cell, n * cell), 0)
    d = ImageDraw.Draw(flat)
    for r in range(n):
        for col in range(n):
            d.rectangle((col * cell, r * cell, col * cell + cell - 1, r * cell + cell - 1),
                        fill=255 if (r + col) % 2 == 0 else 70)
    d.rectangle((0, 0, n * cell - 1, n * cell - 1), outline=255, width=3)
    s = n * cell
    # quad on the output: near edge low-right, far edge high, tilted
    top = min(sh, 300)  # header band (px at half size): board sits top right, under the title area
    quad = [(sw * 0.52, top * 0.06), (sw * 0.90, -top * 0.04), (sw * 1.06, top * 0.95), (sw * 0.40, top * 1.10)]
    try:
        coeffs = _find(quad, [(0, 0), (s, 0), (s, s), (0, s)])
        board = flat.transform((sw, sh), Image.PERSPECTIVE, coeffs, Image.BILINEAR)
    except Exception:
        board = Image.new("L", (sw, sh), 0)
    # fade: strongest in the lower right (where the corner glow is), gone toward the top left
    fade = Image.linear_gradient("L").rotate(90).resize((sw, sh))  # left dark -> right bright
    board = Image.composite(board, Image.new("L", (sw, sh), 0), fade)
    board = board.filter(ImageFilter.GaussianBlur(0.8))
    mask = k.scale_mask(board, 0.17)
    # knight silhouette
    for path in _GLYPH_FONTS:
        if Path(path).exists():
            size = int(min(sh, 300) * 0.48)
            f = ImageFont.truetype(path, size)
            g = Image.new("L", (sw, sh), 0)
            ImageDraw.Draw(g).text((sw * 0.86, min(sh, 300) * 0.30), "\u265e", font=f, fill=255, anchor="mm")
            g = k.scale_mask(g.filter(ImageFilter.GaussianBlur(0.8)), 0.16)
            from PIL import ImageChops  # noqa: PLC0415
            mask = ImageChops.lighter(mask, g)
            break
    return mask.resize((W, h), Image.BICUBIC)


def _backdrop(h: int) -> Image.Image:
    img = k.canvas(h)
    img.paste((150, 52, 70), (0, 0), _board(h))
    return img


def _row(img, e: Mapping, y0: int, first: bool) -> None:
    cy = y0 + ROW_H // 2
    if first:
        k.glow(img, (X0, y0, X1, y0 + ROW_H), opacity=0.28, blur=22, offset=(0, 4))
        k.pill(img, (X0, y0, X1, y0 + ROW_H), gradient=((0.0, (66, 36, 43)), (1.0, (38, 16, 20))),
               stroke_gradient=((0.0, (238, 120, 140)), (0.5, (160, 54, 74)), (1.0, (70, 26, 34))), stroke_w=2)
        k.line(img, (RAIL_X + 14, cy, X0 + 1, cy), (196, 48, 80), 3)
        k.dot(img, (RAIL_X, cy), 34, (12, 2, 5))
        k.dot(img, (RAIL_X, cy), 24, k.ACCENT)
    else:
        k.pill(img, (X0, y0, X1, y0 + ROW_H))
        k.line(img, (RAIL_X + 11, cy, X0 + 1, cy), k.CONNECTOR, 2)
        k.dot(img, (RAIL_X, cy), 22, (10, 4, 6), ring=k.RING, ring_w=2.5)
    num = f"#{e['rank']}"
    num_f = k.font("bold", 40)
    if first:
        k.text_glow(img, (NUM_RIGHT, cy + 15), num, num_f, opacity=0.55, blur=10, anchor="rs", tracking=-0.5)
    k.draw_text(img, (NUM_RIGHT, cy + 15), num, num_f, k.TEXT if e["rank"] <= 3 else k.NUMBER,
                anchor="rs", tracking=-0.5)
    d = 76
    ax = X0 + 18 + d // 2
    k.paste_avatar(img, (ax, cy), d, e.get("avatar"), e["name"], shadow=first)
    tx = ax + d // 2 + 28
    # rating (right)
    rf = k.font("bold", 44)
    rating = str(e["rating"])
    rx = X1 - 40
    if first:
        k.text_glow(img, (rx, cy + 6), rating, rf, opacity=0.5, blur=10, anchor="rs", tracking=-1)
    k.draw_text(img, (rx, cy + 6), rating, rf, k.TEXT, anchor="rs", tracking=-1)
    sub_f = k.font("medium", 20)
    sub = e.get("sub") or ""
    if sub:
        k.draw_text(img, (rx, cy + 36), sub, sub_f, k.TEXT_3, anchor="rs")
    right = max(rf.getlength(rating), sub_f.getlength(sub)) + 70
    maxw = X1 - tx - right
    name_f = k.font("bold", 34)
    user = e.get("username") or ""
    if user:
        k.draw_text(img, (tx, cy - 2), k.fit(e["name"], name_f, maxw), name_f, k.TEXT if first else c.NAME_REST)
        uf = k.font("regular", 24)
        k.draw_text(img, (tx + 1, cy + 30), k.fit("@" + user, uf, maxw), uf, k.TEXT_3)
    else:
        k.draw_text(img, (tx, cy + 12), k.fit(e["name"], name_f, maxw), name_f, k.TEXT if first else c.NAME_REST)


def chess_top10(rows: Sequence[Mapping[str, Any]], fmt: str = "JPEG") -> bytes:
    """rows: dicts with name, username, rating, avatar, games (optional w/d/l)."""
    rows = list(rows)[:10]
    if not rows:
        h = 420
        img = _backdrop(h)
        y = c._header(img, "chess", "TOP 10 · RATING")
        f = k.font("medium", 32)
        k.draw_text(img, (k.MARGIN, y + 60), "no rated games yet", f, c.NAME_REST)
        k.draw_text(img, (k.MARGIN, y + 106), "play /chess to get on the board", k.font("regular", 28), k.TEXT_3)
        return k.encode(img, fmt)
    head = 72 + 62 + 44 + 40
    h = head + len(rows) * (ROW_H + GAP) - GAP + 64
    img = _backdrop(h)
    y = c._header(img, "chess", "TOP 10 · RATING") + 40
    k.rail(img, RAIL_X, y - 24, h, width=3, fade=70)
    for i, r in enumerate(rows):
        e = dict(r)
        e["rank"] = i + 1
        e["name"] = str(e.get("name") or e.get("username") or "unknown")
        if not e.get("sub"):
            w, dr, l_ = e.get("w"), e.get("d"), e.get("l")
            if w is not None:
                e["sub"] = f"{w}W · {dr or 0}D · {l_ or 0}L"
            elif e.get("games"):
                g = int(e["games"])
                e["sub"] = f"{g} game{'s' if g != 1 else ''}"
        _row(img, e, y + i * (ROW_H + GAP), i == 0)
    return k.encode(img, fmt)
