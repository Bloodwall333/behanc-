"""/achievements and /topmusic cards. Plain data in, JPEG bytes out, kit only (docs/DESIGN.md)."""
from __future__ import annotations

from typing import Mapping, Sequence

from . import cards as c
from . import kit as k
from .insights import _head, _hero_pill, _panel
from .renders import clean, handle, num, _rail_rows

W, M = k.WIDTH, k.MARGIN


def achievements(name: str, username, badges: Sequence[Mapping], avatar=None) -> bytes:
    """``badges``: [{title, detail, got (bool), progress 0..1}] in display order."""
    badges = list(badges)
    got = sum(1 for b in badges if b.get('got'))
    rows = (len(badges) + 1) // 2
    tile_h, gap = 168, 20
    H = 64 + 124 + 44 + 236 + 48 + rows * (tile_h + gap) + 44
    img = k.canvas(H)
    nm = clean(name) or 'member'
    y = _head(img, 64, 'achievements', nm, avatar, handle(username) or 'badges')
    y += 44
    _hero_pill(img, (M, y, W - M, y + 236), 'unlocked', f'{got}/{len(badges)}',
               'all badges unlocked' if got == len(badges) else 'keep talking to unlock the rest')
    y += 236 + 48
    half = (W - 2 * M - gap) // 2
    for i, b in enumerate(badges):
        r, col = divmod(i, 2)
        x0 = M + col * (half + gap)
        y0 = y + r * (tile_h + gap)
        box = (x0, y0, x0 + half, y0 + tile_h)
        on = bool(b.get('got'))
        if on:
            k.focus_pill(img, box, radius=40, lift=6)
        else:
            k.pill(img, box, radius=40)
        k.label(img, (x0 + 36, y0 + 50), 'unlocked' if on else 'locked', size=15,
                fill=(214, 160, 172) if on else k.TEXT_3)
        tf = k.fit_size(b['title'], 'bold', 36, 26, half - 72)
        k.draw_text(img, (x0 + 34, y0 + 100), k.fit(b['title'], tf, half - 72), tf, k.TEXT if on else k.TEXT_2)
        df = k.font('medium', 21)
        k.draw_text(img, (x0 + 36, y0 + 138), k.fit(str(b.get('detail') or ''), df, half - 72), df, k.TEXT_2)
        p = max(0.0, min(1.0, float(b.get('progress') or 0)))
        if not on and p > 0:
            k.ring(img, (x0 + half - 52, y0 + 56), 44, p, width=5)
    return k.encode(img)


def top_music(group_name: str, data: Mapping, photo=None, people_photos: Sequence = ()) -> bytes:
    """``data``: total, tracks [{title, artist, count}], people [{name, username, count}], range_label."""
    tracks = list(data.get('tracks') or [])[:5]
    people = list(data.get('people') or [])[:3]
    row_h = 84
    tp_h = 110 + max(1, len(tracks)) * row_h + 30
    rows_h = len(people) * c.REST_H + max(0, len(people) - 1) * c.GAP
    H = 64 + 124 + 44 + 236 + 48 + tp_h + 24 + (rows_h + 110 if people else 0) + 20
    img = k.canvas(H)
    y = _head(img, 64, 'top music', clean(group_name) or 'group', photo, str(data.get('range_label') or 'last 7 days'))
    y += 44
    total = int(data.get('total') or 0)
    _hero_pill(img, (M, y, W - M, y + 236), 'tracks requested', num(total),
               'this week' if total else 'nothing played this week',
               right=(('different tracks', num(data.get('unique') or 0)), ('requesters', num(data.get('requesters') or 0))))
    y += 236 + 48
    _panel(img, (M, y, W - M, y + tp_h), 'most requested', 'plays')
    ty = y + 120
    if not tracks:
        k.draw_text(img, (M + 40, ty + 20), 'Play something with /play', k.font('medium', 26), k.TEXT_2)
    top = max([int(t.get('count') or 0) for t in tracks] or [1]) or 1
    for i, t in enumerate(tracks):
        cy = ty + i * row_h
        k.draw_text(img, (M + 40, cy + 26), str(i + 1), k.font('bold', 30), (214, 160, 172) if i == 0 else k.TEXT_3)
        maxw = W - 2 * M - 260
        tf = k.font('semibold', 28)
        k.draw_text(img, (M + 96, cy + 14), k.fit(clean(t.get('title')) or 'Unknown track', tf, maxw), tf, k.TEXT)
        af = k.font('medium', 20)
        k.draw_text(img, (M + 96, cy + 44), k.fit(clean(t.get('artist')) or '', af, maxw), af, k.TEXT_2)
        n = int(t.get('count') or 0)
        k.draw_text(img, (W - M - 40, cy + 30), num(n), k.font('bold', 30), k.TEXT, anchor='rs')
        bx0, bx1 = M + 96, M + 96 + int(maxw * n / top)
        img.paste((120, 46, 62), (bx0, cy + 62, max(bx0 + 4, bx1), cy + 65))
    y += tp_h + 24
    if people:
        k.label(img, (M, y + 34), 'top requesters', size=16)
        k.rail(img, c.RAIL_X, y + 50, H, width=4, fade=60)
        rows = [dict(rank=i + 1, name=clean(e.get('name')) or handle(e.get('username')) or 'member',
                     value=e.get('count', 0), unit='plays' if e.get('count', 0) != 1 else 'play', avatar=people_photos[i] if i < len(people_photos) else None)
                for i, e in enumerate(people)]
        _rail_rows(img, rows, y + 70, None)
    return k.encode(img)
