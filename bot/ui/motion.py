"""/rewind: a ~8 s motion recap of the last 14 days, in the kit style, as MP4 (H.264).

Plain data in, an MP4 file out. Pillow only (no numpy/OpenCV on the tablet): every
static layer (canvas, panels, avatars, names, row plates) is drawn once; a frame is a
copy of the settled canvas plus the moving parts (bars, the self-drawing line and its
glow, the racing rows, counters, light sweeps). Raw RGB frames are streamed into one
ffmpeg process via stdin.

Four scenes joined by transitions: kinetic title -> (iris zoom-through) -> dashboard
(chart, hero, race) -> (light-streak wipe) -> total roll-up -> (zoom) -> BEHANC · REWIND
outro. Silent; sent as a looping animation.

Landscape 16:9. Speed knobs (env): BEHANC_MOTION_FPS (default 20) and BEHANC_MOTION_WIDTH
(default 960 -> 960x540, light enough for the ARM tablet; 1280 -> 720p).
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
from functools import lru_cache
from typing import Mapping, Sequence

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from . import kit as k
from .renders import clean, num

DURATION = 9.6
TITLE = (0.0, 1.75)        # kinetic title card (iris opens 1.3 -> 1.75)
INTRO = (1.4, 2.25)        # panels rise in
SWEEP = (2.05, 5.5)        # the day cursor runs across the 14 days
WIPE = (6.75, 7.2)         # dashboard -> total
TOTAL = (6.75, 8.5)        # total roll-up scene
OUTRO = (8.25, 9.6)        # brand outro (zoom-through from the total at 8.25 -> 8.55)
PUSH = 0.04                # slow camera push over the whole clip
HOT = (255, 120, 146)
BAR_DIM = ((0.0, (120, 38, 56)), (1.0, (64, 20, 30)))
BAR_HOT = ((0.0, (255, 104, 132)), (1.0, (196, 30, 62)))


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, default))))
    except ValueError:
        return default


# --------------------------------------------------------------------- easing


def clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else hi if v > hi else v


def ease_out(t: float) -> float:
    t = clamp(t)
    return 1 - (1 - t) ** 3


def ease_in_out(t: float) -> float:
    t = clamp(t)
    return 4 * t ** 3 if t < 0.5 else 1 - (-2 * t + 2) ** 3 / 2


def ease_back(t: float) -> float:
    t = clamp(t)
    c1 = 1.5
    return 1 + (c1 + 1) * (t - 1) ** 3 + c1 * (t - 1) ** 2


def ease_elastic(t: float) -> float:
    t = clamp(t)
    if t in (0.0, 1.0):
        return t
    return 2 ** (-10 * t) * math.sin((t * 10 - 0.75) * (2 * math.pi / 3)) + 1


def phase(t: float, span: tuple[float, float]) -> float:
    return clamp((t - span[0]) / (span[1] - span[0]))


# ------------------------------------------------------------------ primitives


@lru_cache(maxsize=8)
def _cap_masks(d: int) -> tuple[Image.Image, Image.Image]:
    """Left/right (or top/bottom) half circles of a d-px pill end."""
    c = k.circle_mask(d)
    return c.crop((0, 0, d // 2, d)), c.crop((d // 2, 0, d, d))


def hpill_mask(w: int, h: int) -> Image.Image:
    """Horizontal pill mask of any width without growing the round_mask cache."""
    w = max(w, h)
    m = Image.new("L", (w, h), 0)
    left, right = _cap_masks(h)
    m.paste(left, (0, 0))
    m.paste(255, (h // 2, 0, w - (h - h // 2), h))
    m.paste(right, (w - right.width, 0))
    return m


def vpill_mask(w: int, h: int) -> Image.Image:
    return hpill_mask(h, w).transpose(Image.Transpose.ROTATE_90)


def alpha_layer(layer: Image.Image, a: float) -> Image.Image:
    if a >= 0.999:
        return layer
    out = layer.copy()
    out.putalpha(k.scale_mask(layer.getchannel("A"), a))
    return out


def crop_layer(img: Image.Image, box) -> Image.Image:
    """An RGBA cut of a drawn region (used to animate parts of a static card)."""
    return img.crop(box).convert("RGBA")


@lru_cache(maxsize=4)
def _sweep_band(w: int, h: int) -> Image.Image:
    """A soft diagonal light band, ``w`` wide (it travels across a region)."""
    band = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(band)
    bw = max(8, w // 10)
    cx = w // 2
    d.polygon([(cx - bw, h), (cx - bw // 3 + h // 3, 0), (cx + bw // 3 + h // 3, 0), (cx + bw, h)], fill=255)
    return band.filter(ImageFilter.GaussianBlur(bw / 2.5))


def light_sweep(img: Image.Image, box, mask: Image.Image, progress: float, strength: float = 0.28) -> None:
    if not 0 < progress < 1:
        return
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    band = _sweep_band(w * 2, h)
    off = int((1 - progress) * w * 1.5 - w * 0.25)
    cut = band.crop((off, 0, off + w, h))
    cut = ImageChops.multiply(cut, mask).point(k._alpha_lut(round(strength, 3)))
    img.paste((255, 214, 222), (x0, y0), cut)


@lru_cache(maxsize=4)
def _dot_glow(d: int, blur: float) -> Image.Image:
    pad = int(blur * 3)
    m = Image.new("L", (d + 2 * pad, d + 2 * pad), 0)
    ImageDraw.Draw(m).ellipse((pad, pad, pad + d, pad + d), fill=255)
    return m.filter(ImageFilter.GaussianBlur(blur))


# ---------------------------------------------------------------------- scene


class Replay:
    """Lays out the card once, then draws frame ``i`` on demand."""

    def __init__(self, title: str, data: Mapping, group_photo=None, photos: Sequence = (), width: int = 1280,
                 fps: int = 30):
        self.S = width / 1280
        self.W = int(round(width / 2)) * 2
        self.H = int(round(width * 9 / 16 / 2)) * 2
        self.fps = fps
        self.frames = int(DURATION * fps)
        days = [max(0, int(v or 0)) for v in (data.get("days") or [])][-14:]
        self.days = [0] * (14 - len(days)) + days
        labels = list(data.get("day_labels") or [])[-14:]
        self.labels = [""] * (14 - len(labels)) + labels
        full = list(data.get("day_names") or [])[-14:]
        self.full = [""] * (14 - len(full)) + full if full else self.labels
        self.total = sum(self.days)
        self.cum = [0]
        for v in self.days:
            self.cum.append(self.cum[-1] + v)
        mem = []
        for i, m in enumerate(list(data.get("members") or [])[:5]):
            series = [max(0, int(v or 0)) for v in (m.get("series") or [])][-14:]
            series = [0] * (14 - len(series)) + series
            cum = [0]
            for v in series:
                cum.append(cum[-1] + v)
            name = clean(m.get("name") or m.get("username") or "member", 60) or "member"
            mem.append(dict(name=name, cum=cum, photo=photos[i] if i < len(photos) else None))
        self.members = mem
        self.title = clean(title, 80) or "group"
        self.range_label = clean(data.get("range_label") or "", 40)
        self.active = int(data.get("active") or 0)
        busiest = max(range(14), key=lambda i: self.days[i]) if self.total else None
        self.busiest = busiest
        self._build(group_photo)
        self._build_title()
        self._build_end()
        self._plan_rows()
        rnd = __import__("random").Random(812)
        self.embers = [(rnd.random(), rnd.random(), 0.4 + rnd.random(), rnd.choice((6, 8, 10, 14))) for _ in range(26)]
        self.embers.sort(key=lambda e: e[3])  # far (small, slow) first: parallax
        step = self.u(64)
        self.grid_step = step
        gm = Image.new("L", (self.W + step, self.H + step), 0)
        gd = ImageDraw.Draw(gm)
        for gx in range(0, gm.width, step):
            gd.line((gx, 0, gx, gm.height), fill=255, width=1)
        for gy in range(0, gm.height, step):
            gd.line((0, gy, gm.width, gy), fill=255, width=1)
        vig = _orb_mask(max(self.W, self.H)).resize((self.W + step, self.H + step), Image.BILINEAR)
        self.grid = ImageChops.multiply(gm, vig).point(k._alpha_lut(0.16))

    def u(self, v: float) -> int:
        return int(round(v * self.S))

    # .............................................................. static
    def _build(self, group_photo) -> None:
        """Landscape 16:9 layout (units are px at 1280 wide): header and chart on the
        left, hero total and the top-5 race on the right."""
        u, W, H = self.u, self.W, self.H
        M = u(48)
        self.M = M
        split = u(752)                      # left column ends here
        rx = split + u(32)                  # right column starts here
        top = u(150)                        # panels start under the header
        self.bg = k.background(W, H).copy()
        bg = self.bg
        # header layer
        tmp = bg.crop((0, 0, W, top - u(8)))
        d = u(80)
        cx, cy = M + d // 2, u(30) + d // 2
        k.ring_avatar(tmp, (cx, cy), d, group_photo, self.title)
        tx = cx + d // 2 + u(28)
        maxw = W - M - tx
        k.kicker(tmp, (tx, cy - u(20)), "rewind · 14 days", size=u(14))
        nf = k.fit_size(self.title, "bold", u(40), u(26), maxw)
        k.draw_text(tmp, (tx - 2, cy + u(18)), k.fit(self.title, nf, maxw), nf, k.TEXT)
        if self.range_label:
            k.draw_text(tmp, (tx, cy + u(46)), self.range_label, k.font("medium", u(19)), k.TEXT_2)
        self.head_layer = tmp.convert("RGBA")
        # hero pill (top of the right column)
        self.hero_box = (rx, top, W - M, top + u(168))
        x0, y0, x1, y1 = self.hero_box
        hero = bg.copy()
        k.focus_pill(hero, self.hero_box, radius=u(40), lift=u(10))
        k.label(hero, (x0 + u(32), y0 + u(42)), "messages · 14 days", size=u(14), fill=(206, 198, 201))
        pad = u(8)
        self.hero_layer = crop_layer(hero, (0, y0 - pad, W, y1 + u(30)))
        self.hero_off = y0 - pad
        self.hero_mask = k.round_mask(x1 - x0, y1 - y0, u(40))
        side = Image.new("RGBA", (W, y1 - y0), (0, 0, 0, 0))
        sx = x1 - u(32)
        for j, (lab, val) in enumerate((("active members", num(self.active)),
                                        ("busiest day", self.full[self.busiest] if self.busiest is not None else "-"))):
            yy = u(42) + j * u(68)
            k.label(side, (sx, yy), lab, size=u(13), fill=(206, 198, 201), anchor="rs")
            vf = k.fit_size(val, "semibold", u(26), u(18), u(150))
            k.draw_text(side, (sx, yy + u(34)), val, vf, k.TEXT, anchor="rs")
        self.side_layer = side
        # chart panel (left column)
        self.chart_box = (M, top, split, H - M)
        cx0, cy0, cx1, cy1 = self.chart_box
        chart = bg.copy()
        k.pill(chart, self.chart_box, radius=u(36))
        k.label(chart, (cx0 + u(32), cy0 + u(44)), "messages per day", size=u(14))
        self.plot = (cx0 + u(32), cy0 + u(96), cx1 - u(32), cy1 - u(54))
        px0, py0, px1, py1 = self.plot
        slot = (px1 - px0) / 14
        self.slot = slot
        self.bar_w = max(6, int(slot * 0.5)) // 2 * 2
        track = vpill_mask(self.bar_w, py1 - py0)
        for i in range(14):
            bx = int(px0 + slot * i + (slot - self.bar_w) / 2)
            chart.paste((36, 16, 21), (bx, py0), track)
        self.chart_layer = crop_layer(chart, (0, cy0, W, cy1 + 1))
        # race panel (under the hero)
        rtop = y1 + u(38)
        self.row_h = u(52)
        self.row_gap = u(6)
        self.row_y0 = rtop + u(18)
        self.rail_x = rx + u(50)
        race = bg.copy()
        k.kicker(race, (rx, rtop), "race to the top", size=u(14))
        n = max(1, len(self.members))
        k.rail(race, self.rail_x, self.row_y0 - u(6), self.row_y0 + n * (self.row_h + self.row_gap) + u(4),
               width=max(2, u(3)))
        rf = k.font("bold", u(28))
        for i in range(len(self.members)):
            ry = self.row_y0 + i * (self.row_h + self.row_gap) + self.row_h // 2
            k.draw_text(race, (self.rail_x - u(18), ry + u(10)), f"#{i + 1}", rf, k.NUMBER, anchor="rs")
            k.dot(race, (self.rail_x, ry), u(16), k.BG, ring=k.RING, ring_w=max(1.5, 2.2 * self.S))
            k.line(race, (self.rail_x + u(8), ry, self.rail_x + u(26), ry), k.CONNECTOR, max(1, u(2)))
        self.race_off = rtop - u(30)
        self.race_layer = crop_layer(race, (0, self.race_off, W, H))
        rx0 = self.rail_x + u(26)
        self.row_x = rx0
        rw = W - M - rx0
        self.row_w = rw
        plate = Image.new("RGB", (rw, self.row_h), k.BG)
        k.pill(plate, (0, 0, rw, self.row_h), fill=k.SURFACE_REST, stroke=k.STROKE_REST, stroke_w=1.5)
        self.plate = plate.convert("RGBA")
        self.plate.putalpha(k.round_mask(rw, self.row_h, None))
        g = u(28)
        lead = Image.new("RGB", (rw + 2 * g, self.row_h + 2 * g), k.BG)
        lmask = Image.new("L", lead.size, 0)
        k.glow(lmask, (g, g, g + rw, g + self.row_h + u(4)), color=255, opacity=0.5, blur=u(16))
        lead.paste(k.ACCENT, (0, 0), lmask)
        k.pill(lead, (g, g, g + rw, g + self.row_h), radius=None,
               gradient=((0.0, (76, 40, 48)), (1.0, (36, 14, 18))),
               stroke_gradient=((0.0, (248, 136, 156)), (0.5, k.STROKE_HI), (1.0, (90, 30, 42))), stroke_w=2.0)
        full = lmask.copy()
        full.paste(255, (g, g), k.round_mask(rw, self.row_h, None))
        self.lead = lead.convert("RGBA")
        self.lead.putalpha(full)
        self.lead_pad = g
        ad = u(40)
        self.av_d = ad
        self.bar_x = u(60)
        self.bar_max = rw - self.bar_x - u(92)
        nfnt = k.font("semibold", u(19))
        for m in self.members:
            m["av"] = k.avatar(m["photo"], ad, m["name"])
            nm = Image.new("RGBA", (self.bar_max, u(28)), (0, 0, 0, 0))
            k.draw_text(nm, (0, u(21)), k.fit(m["name"], nfnt, self.bar_max), nfnt, k.TEXT)
            m["name_img"] = nm
        self.final_max = max([m["cum"][-1] for m in self.members] or [1]) or 1
        self.day_max = max(self.days) or 1
        settled = bg.copy()
        for layer, y in self._layers():
            settled.paste(layer, (0, y), layer)
        self.settled = settled
        self.lfont = k.font("medium", u(15))
        self.vfont = k.font("semibold", u(20))
        self.tipfont = k.font("bold", u(18))

    def _layers(self):
        return ((self.head_layer, 0), (self.chart_layer, self.chart_box[1]),
                (self.hero_layer, self.hero_off), (self.race_layer, self.race_off))

    def _build_title(self) -> None:
        """Letter sprites for the kinetic opener: REWIND / 14 DAYS / total."""
        u = self.u
        big = k.font("bold", u(170))
        self.letters = []
        word = "REWIND"
        widths = [big.getlength(ch) for ch in word]
        x = (self.W - sum(widths) - u(4) * (len(word) - 1)) / 2
        self.word_box = (int(x) - u(10), int(self.H * 0.6) - u(150), int(x + sum(widths)) + u(30), int(self.H * 0.6) + u(10))
        wm = Image.new("L", (self.word_box[2] - self.word_box[0], self.word_box[3] - self.word_box[1]), 0)
        wd = ImageDraw.Draw(wm)
        xx = x
        for ch, w in zip(word, widths):
            wd.text((xx - self.word_box[0], int(self.H * 0.6) - self.word_box[1]), ch, font=big, fill=255, anchor="ls")
            xx += w + u(4)
        self.word_mask = wm
        for ch, w in zip(word, widths):
            pad = u(36)
            im = Image.new("RGBA", (int(w) + 2 * pad, u(230)), (0, 0, 0, 0))
            m = Image.new("L", im.size, 0)
            ImageDraw.Draw(m).text((pad, u(180)), ch, font=big, fill=255, anchor="ls")
            halo = m.filter(ImageFilter.GaussianBlur(u(16))).point(k._alpha_lut(0.8))
            im.paste(k.ACCENT + (255,), (0, 0), halo)
            im.paste(k.TEXT + (255,), (0, 0), m)
            self.letters.append((im, int(x - pad)))
            x += w + u(4)
        sub = Image.new("RGBA", (self.W, u(50)), (0, 0, 0, 0))
        k.label(sub, (self.W // 2, u(34)), f"last 14 days  ·  {num(self.total)} messages", size=u(22),
                fill=(232, 170, 184), anchor="ms")
        self.title_sub = sub

    def _title(self, img, t) -> None:
        u = self.u
        out = 0.0
        base_y = int(self.H * 0.6)
        ka = ease_out(t / 0.5)
        k.label(img, (self.W // 2, base_y - u(190) + int((1 - ka) * u(14))), "behanc  ·  presents", size=u(16),
                fill=k.mix(k.BG, (232, 170, 184), ka), anchor="ms")
        for i, (im, x) in enumerate(self.letters):
            p = ease_back((t - 0.05 - i * 0.06) / 0.5)
            if p <= 0:
                continue
            a = clamp(p) * (1 - out)
            if a <= 0.01:
                continue
            lay = alpha_layer(im, a)
            img.paste(lay, (x, base_y - u(180) + int((1 - p) * u(120))), lay)
        line_p = ease_out((t - 0.3) / 0.5)
        if line_p > 0 and out < 1:
            lw = int(self.W * 0.5 * line_p)
            ly = base_y + u(36)
            m = hpill_mask(max(u(6), lw), u(6))
            img.paste(HOT, ((self.W - m.width) // 2, ly), k.scale_mask(m, 1 - out))
            g = _bar_glow(max(u(24), lw + u(24)), u(30), u(10))
            img.paste(k.ACCENT, ((self.W - g.width) // 2, ly - u(12)), k.scale_mask(g, 1 - out))
        sp = ease_out((t - 0.5) / 0.4) * (1 - out)
        if sp > 0.01:
            lay = alpha_layer(self.title_sub, sp)
            img.paste(lay, (0, base_y + u(52) + int((1 - sp) * u(20))), lay)
        light_sweep(img, self.word_box, self.word_mask, phase(t, (0.75, 1.3)), 0.55)

    def _embers(self, img, t) -> None:
        u = self.u
        for x, y, speed, d in self.embers:
            yy = (y - t * speed * 0.09) % 1.0
            a = math.sin(math.pi * yy) * (0.35 + 0.25 * math.sin(t * 3 + x * 20))
            if a <= 0.03:
                continue
            gd = _dot_glow(u(d), u(d) * 0.6)
            px = int(x * self.W + u(18) * math.sin(t * 1.3 + y * 9))
            img.paste((255, 92, 120), (px, int(yy * self.H)), k.scale_mask(gd, round(min(1.0, a), 2)))

    # .......................................................... race plan
    def cursor(self, t: float) -> float:
        return 14 * ease_in_out(phase(t, SWEEP))

    @staticmethod
    def _at(cum: Sequence[int], c: float) -> float:
        i = int(c)
        if i >= 14:
            return float(cum[14])
        return cum[i] + (cum[i + 1] - cum[i]) * (c - i)

    def _plan_rows(self) -> None:
        """Per-frame slot position of every member. A rank change starts a 0.4 s eased
        glide from where the row is now; the row that gains places is drawn on top and
        nudged sideways so two plates never sit flat on each other."""
        n = len(self.members)
        first = sorted(range(n), key=lambda j: (-self.members[j]["cum"][1], j))
        pos = [0.0] * n
        for r, j in enumerate(first):
            pos[j] = float(r)
        tw = [(p, p, -1.0) for p in pos]  # from, to, start time
        dur = 0.4
        self.row_pos = []
        for f in range(self.frames):
            t = f / self.fps
            c = self.cursor(t)
            vals = [self._at(m["cum"], c) for m in self.members]
            rank_by = vals if c >= 1.0 else [m["cum"][1] for m in self.members]  # no churn on day-0 noise
            order = sorted(range(n), key=lambda j: (-rank_by[j], j))
            target = {j: r for r, j in enumerate(order)}
            lift = [0.0] * n
            for j in range(n):
                a, b, st = tw[j]
                if target[j] != b:
                    tw[j] = (pos[j], float(target[j]), t)
                a, b, st = tw[j]
                p = ease_in_out((t - st) / dur) if st >= 0 else 1.0
                pos[j] = a + (b - a) * p
                if b < a and p < 1:
                    lift[j] = math.sin(math.pi * p)
            z = sorted(range(n), key=lambda j: (lift[j] > 0, -pos[j]))
            self.row_pos.append((list(pos), vals, order[0] if n else None, lift, z))
        self.lead_changes = [SWEEP[0] + 0.25]
        for f in range(1, len(self.row_pos)):
            if self.row_pos[f][2] != self.row_pos[f - 1][2] and f / self.fps > SWEEP[0] + 0.3:
                self.lead_changes.append(f / self.fps)

    # .............................................................. frame
    def frame(self, f: int) -> Image.Image:
        """Pick the scene (or blend two across a transition) for frame ``f``."""
        t = f / self.fps
        if t < 1.3:
            img = self._title_scene(t)
        elif t < TITLE[1]:
            img = _iris(self._title_scene(t, zoom=1 + 1.4 * ease_in_out((t - 1.3) / 0.45) ** 2),
                        self._dash(t, f), ease_in_out((t - 1.3) / 0.45), self.u)
        elif t < WIPE[0]:
            img = self._dash(t, f)
        elif t < WIPE[1]:
            p = ease_in_out(phase(t, WIPE))
            img = _wipe(self._dash(t, f, blur=p), self._total_scene(t), p, self.u)
        elif t < OUTRO[0]:
            img = self._total_scene(t)
        elif t < OUTRO[0] + 0.3:
            p = ease_in_out((t - OUTRO[0]) / 0.3)
            img = Image.blend(self._total_scene(t, zoom=1 + 0.5 * p * p), self._outro_scene(t), p)
        else:
            img = self._outro_scene(t)
        if t < 0.25:  # fade up from black
            img = Image.blend(Image.new("RGB", img.size, (0, 0, 0)), img, ease_out(t / 0.25))
        elif t > DURATION - 0.35:  # and back down, so the loop is seamless
            img = Image.blend(img, Image.new("RGB", img.size, (0, 0, 0)), ease_in_out((t - DURATION + 0.35) / 0.35))
        return img

    # ........................................................... scenes
    def _atmos(self, img, t, drift: float = 1.0) -> None:
        """Scrolling grid + light leak + parallax embers (the scene backdrop)."""
        st = self.grid_step
        o = int(t * self.u(26) * drift) % st
        img.paste((120, 40, 58), (-o, -o), self.grid)
        self._orb(img, t)
        self._embers(img, t)

    def _title_scene(self, t, zoom: float = 1.0) -> Image.Image:
        img = self.bg.copy()
        self._atmos(img, t)
        self._title(img, t)
        return _zoom(img, zoom)

    def _build_end(self) -> None:
        """Sprites for the total scene and the outro."""
        u, W, H = self.u, self.W, self.H
        self.big = k.font("bold", u(176))
        chips = []
        top = max(self.members, key=lambda m: m["cum"][-1]) if self.members else None
        for lab, val in (("active members", num(self.active)),
                         ("busiest day", self.full[self.busiest] if self.busiest is not None else "-"),
                         ("top voice", top["name"] if top else "-")):
            vf = k.fit_size(val, "semibold", u(26), u(16), u(250))
            cw = max(u(200), int(k.text_width(val, vf)) + u(60))
            ch = u(86)
            g = u(14)
            im = Image.new("RGB", (cw + 2 * g, ch + 2 * g), k.BG)
            k.pill(im, (g, g, g + cw, g + ch), radius=u(28), fill=k.SURFACE_REST, stroke=k.STROKE_REST, stroke_w=1.5)
            k.label(im, (g + cw // 2, g + u(32)), lab, size=u(13), fill=(206, 198, 201), anchor="ms")
            k.draw_text(im, (g + cw // 2, g + u(68)), k.fit(val, vf, u(250)), vf, k.TEXT, anchor="ms")
            m = Image.new("L", im.size, 0)
            m.paste(k.round_mask(cw, ch, u(28)), (g, g))
            im = im.convert("RGBA")
            im.putalpha(m)
            chips.append(im)
        self.chips = chips
        gap = u(26)
        tot = sum(c.width for c in chips) + gap * (len(chips) - 1)
        xs, x = [], (W - tot) // 2
        for c in chips:
            xs.append(x)
            x += c.width + gap
        self.chip_x = xs
        # outro word
        ofont = k.font("bold", u(96))
        self.brand = []
        for word in ("BEHANC", " · ", "REWIND"):
            wm = Image.new("L", (int(ofont.getlength(word)) + u(40), u(140)), 0)
            ImageDraw.Draw(wm).text((u(20), u(110)), word, font=ofont, fill=255, anchor="ls")
            self.brand.append(wm)
        bw = sum(m.width for m in self.brand) - u(40) * 2
        self.brand_w = bw
        bm = Image.new("L", (bw + u(40), u(140)), 0)
        x = 0
        for m in self.brand:
            bm.paste(m, (x, 0), m)
            x += m.width - u(40)
        self.brand_mask = bm
        self.brand_halo = bm.filter(ImageFilter.GaussianBlur(u(18))).point(k._alpha_lut(0.7))

    def _total_scene(self, t, zoom: float = 1.0) -> Image.Image:
        u, W, H = self.u, self.W, self.H
        img = self.bg.copy()
        self._atmos(img, t, 2.0)
        t0 = TOTAL[0] + 0.1
        ka = ease_out((t - t0) / 0.4)
        k.label(img, (W // 2, int(H * 0.25) + int((1 - ka) * u(16))), f"messages  ·  {self.range_label or 'last 14 days'}",
                size=u(18), fill=k.mix(k.BG, (232, 170, 184), ka), anchor="ms")
        # roll-up with vertical motion blur proportional to speed
        rp = (t - t0 - 0.1) / 0.8
        v = ease_out(rp)
        speed = 3 * (1 - clamp(rp)) ** 2 if 0 < rp < 1 else 0.0
        txt = num(int(round(self.total * v)))
        tw = int(self.big.getlength(txt)) + u(80)
        th = u(220)
        m = Image.new("L", (tw, th), 0)
        ImageDraw.Draw(m).text((tw // 2, u(180)), txt, font=self.big, fill=255, anchor="ms")
        if speed > 0.05:
            sh = max(4, int(th / (1 + speed * 6)))
            m = m.resize((tw, sh), Image.BILINEAR).resize((tw, th), Image.BILINEAR)
        land = math.exp(-((t - t0 - 0.9) / 0.18) ** 2)
        scale = 1 + 0.06 * land
        if scale > 1.002:
            m = m.resize((int(tw * scale), int(th * scale)), Image.BILINEAR)
        x, y = (W - m.width) // 2, int(H * 0.53) - int(m.height * 0.82)
        if rp > 0:
            img.paste(k.ACCENT, (x, y), m.filter(ImageFilter.GaussianBlur(u(20))).point(k._alpha_lut(round(0.5 + 0.4 * land, 2))))
            img.paste(k.TEXT, (x, y), m)
        # shockwave ring when the count lands
        rr = (t - t0 - 0.9) / 0.5
        if 0 < rr < 1:
            r = int(u(240) + ease_out(rr) * u(260))
            ring = Image.new("L", (W, H), 0)
            ImageDraw.Draw(ring).ellipse((W // 2 - r, int(H * 0.45) - r * 0.55, W // 2 + r, int(H * 0.45) + r * 0.55),
                                         outline=255, width=max(2, u(4)))
            img.paste(HOT, (0, 0), ring.point(k._alpha_lut(round(0.5 * (1 - rr) ** 2, 2))))
        ly = int(H * 0.53) + u(22)
        lp = ease_out((t - t0 - 0.3) / 0.8)
        if lp > 0:
            lw = int(u(520) * lp)
            img.paste(HOT, ((W - lw) // 2, ly), hpill_mask(max(u(6), lw), u(5)))
        for i, (c, cx) in enumerate(zip(self.chips, self.chip_x)):
            p = ease_back((t - t0 - 0.85 - i * 0.1) / 0.45)
            if p <= 0:
                continue
            sc = max(0.3, p)
            im = c if abs(sc - 1) < 0.01 else c.resize((max(1, int(c.width * sc)), max(1, int(c.height * sc))), Image.BILINEAR)
            im = alpha_layer(im, clamp(p))
            img.paste(im, (cx + (c.width - im.width) // 2, int(H * 0.64) + (c.height - im.height) // 2), im)
        return _zoom(img, zoom)

    def _outro_scene(self, t) -> Image.Image:
        u, W, H = self.u, self.W, self.H
        img = self.bg.copy()
        self._atmos(img, t, 3.0)
        t0 = OUTRO[0] + 0.15
        cy = int(H * 0.5)
        x = (W - self.brand_w) // 2 - u(20)
        p_all = ease_out((t - t0) / 0.6)
        img.paste(k.ACCENT, (x, cy - u(110)), k.scale_mask(self.brand_halo, round(0.8 * p_all, 2)))
        for i, m in enumerate(self.brand):
            p = ease_back((t - t0 - i * 0.12) / 0.5)
            if p > 0:
                spread = (1 - p) * u(160) * (i - 1)
                img.paste(k.TEXT if i != 1 else HOT, (x + int(spread), cy - u(110) + int((1 - clamp(p)) * u(30))),
                          k.scale_mask(m, round(clamp(p), 2)))
            x += m.width - u(40)
        lp = ease_out((t - t0 - 0.3) / 0.6)
        if lp > 0:
            lw = int(self.brand_w * lp)
            img.paste(HOT, ((W - lw) // 2, cy + u(26)), hpill_mask(max(u(6), lw), u(5)))
            k.label(img, (W // 2, cy + u(76)), "your group, in motion", size=u(18),
                    fill=k.mix(k.BG, (206, 198, 201), lp), anchor="ms")
        bx = (W - self.brand_w) // 2 - u(20)
        light_sweep(img, (bx, cy - u(110), bx + self.brand_mask.width, cy + u(30)), self.brand_mask,
                    phase(t, (t0 + 0.45, t0 + 1.05)), 0.7)
        return img

    def _dash(self, t: float, f: int, blur: float = 0.0) -> Image.Image:
        u, W = self.u, self.W
        intro = phase(t, INTRO)
        if intro >= 1:
            img = self.settled.copy()
        else:
            img = self.bg.copy()
            for j, (layer, y) in enumerate(self._layers()):
                p = ease_out((t - INTRO[0] - j * 0.12) / 0.6)
                if p <= 0:
                    continue
                lay = alpha_layer(layer, p)
                img.paste(lay, (0, y + int((1 - p) * u(40))), lay)
        self._orb(img, t)
        c = self.cursor(t)
        self._chart(img, t, c)
        self._hero(img, t, c)
        self._race(img, t, f)
        self._embers(img, t)
        self._badge(img, t, f)
        # camera push: a slow eased zoom, plus a kick when the count lands
        kick = 0.012 * math.exp(-((t - SWEEP[1] - 0.15) / 0.3) ** 2)
        z = 1 + PUSH * ease_in_out(t / DURATION) + kick
        if z > 1.001:
            cw, ch = self.W / z, self.H / z
            x0, y0 = (self.W - cw) / 2, (self.H - ch) * 0.45
            img = img.resize((self.W, self.H), Image.BILINEAR, box=(x0, y0, x0 + cw, y0 + ch))
        if blur > 0.02:  # glitch-free blur out into the wipe
            img = img.filter(ImageFilter.BoxBlur(max(1, int(self.u(14) * blur))))
        return img

    def _badge(self, img, t, f) -> None:
        """Rank-1 badge pop + shockwave whenever the lead changes hands."""
        if not self.members or t < SWEEP[0]:
            return
        last = None
        for ct in self.lead_changes:
            if ct <= t:
                last = ct
        if last is None:
            return
        p = (t - last) / 0.55
        if p >= 1:
            return
        u = self.u
        cx, cy = self.rail_x, self.row_y0 + self.row_h // 2
        r = int(u(10) + ease_out(p) * u(40))
        ring = Image.new("L", (2 * r + 8, 2 * r + 8), 0)
        ImageDraw.Draw(ring).ellipse((4, 4, 4 + 2 * r, 4 + 2 * r), outline=255, width=max(2, u(3)))
        img.paste(HOT, (cx - r - 4, cy - r - 4), ring.point(k._alpha_lut(round(0.8 * (1 - p), 2))))
        d = int(u(16) * (1 + 0.9 * math.sin(math.pi * clamp(p * 1.4))))
        k.dot(img, (cx, cy), d, k.ACCENT, ring=(255, 236, 240), ring_w=max(1.5, u(2)))

    def _orb(self, img, t) -> None:
        """A slow light leak drifting across the card: the 'camera' feels alive."""
        d = self.u(700)
        m = _orb_mask(d)
        a = 0.5 - 0.5 * math.cos(2 * math.pi * t / DURATION)
        x = int(self.W * (0.85 - 0.75 * t / DURATION) - d / 2)
        y = int(self.H * (0.28 + 0.3 * math.sin(t / DURATION * math.pi)) - d / 2)
        img.paste((255, 70, 104), (x, y), m.point(k._alpha_lut(round(0.05 + 0.05 * a, 2))))

    def _chart(self, img, t, c) -> None:
        u = self.u
        px0, py0, px1, py1 = self.plot
        ph = py1 - py0
        tops = []
        for i, v in enumerate(self.days):
            g = ease_elastic((c - i + 0.4) / 1.6) if t >= SWEEP[0] else 0.0
            bx = int(px0 + self.slot * i + (self.slot - self.bar_w) / 2)
            full = max(self.bar_w, int(ph * v / self.day_max)) if v else 0
            h = min(int(full * g), ph + u(16))
            top = py1 - full
            tops.append((bx + self.bar_w / 2, top - u(20)))
            lab_a = clamp((c - i) / 0.6)
            if lab_a > 0 and self.labels[i]:
                hot = i == self.busiest and c >= 14
                fill = k.mix(k.BG, k.TEXT if hot else k.TEXT_3, lab_a)
                k.draw_text(img, (bx + self.bar_w / 2, py1 + u(34)), self.labels[i], self.lfont, fill, anchor="ms")
            if h < 2:
                continue
            h = max(h, self.bar_w) if g > 0.3 else h
            hot = i == self.busiest and c >= i + 0.5
            if hot:
                glow_a = clamp((c - i - 0.5) / 1.0)
                k.glow(img, (bx, py1 - h, bx + self.bar_w, py1), opacity=round(0.5 * glow_a, 2), blur=u(18))
            grad = k.vgradient(self.bar_w, ph + u(20), BAR_HOT if hot else BAR_DIM)
            m = vpill_mask(self.bar_w, h) if h >= self.bar_w else hpill_mask(self.bar_w, max(1, h))
            img.paste(grad.crop((0, 0, self.bar_w, h)), (bx, py1 - h), m)
        # the trend line draws itself over the bar tops, with a glowing head
        if c <= 0.02:
            return
        pts = [tops[0]]
        for i in range(1, 14):
            if c >= i:
                pts.append(tops[i])
            else:
                a, b = tops[i - 1], tops[i]
                fr = c - (i - 1)
                pts.append((a[0] + (b[0] - a[0]) * fr, a[1] + (b[1] - a[1]) * fr))
                break
        x0, y0 = self.chart_box[0], self.plot[1] - u(60)
        x1, y1 = self.chart_box[2], self.plot[3]
        q = 3
        gw, gh = (x1 - x0) // q, (y1 - y0) // q
        gm = Image.new("L", (gw, gh), 0)
        ImageDraw.Draw(gm).line([((x - x0) / q, (y - y0) / q) for x, y in pts], fill=255, width=max(2, u(7) // q),
                                joint="curve")
        gm = gm.filter(ImageFilter.GaussianBlur(u(7) / q)).resize((x1 - x0, y1 - y0), Image.BILINEAR)
        img.paste(k.ACCENT, (x0, y0), gm.point(k._alpha_lut(0.9)))
        d = ImageDraw.Draw(img)
        d.line(pts, fill=HOT, width=max(2, u(4)), joint="curve")
        hx, hy = pts[-1]
        if c < 14:  # scanning beam under the head
            beam = _beam(max(2, u(3)), max(8, (self.plot[3] - int(hy)) // 8 * 8), u(6))
            img.paste(k.ACCENT, (int(hx - beam.width / 2), int(hy)), beam)
        if c < 14.0 or t < SWEEP[1] + 0.8:
            pulse = 1 + 0.18 * math.sin(t * 9)
            gd = _dot_glow(u(26), u(10))
            gs = int(gd.width * pulse)
            img.paste(k.ACCENT, (int(hx - gs / 2), int(hy - gs / 2)), gd.resize((gs, gs), Image.BILINEAR))
        k.dot(img, (hx, hy), u(16), (255, 236, 240), ring=k.ACCENT, ring_w=max(2, u(3)))
        # tooltip with the running day value
        i = min(13, int(c))
        val = self.days[i]
        tip = num(val)
        tw = int(k.text_width(tip, self.tipfont)) + u(28)
        th = u(38)
        tx = int(clamp(hx - tw / 2, self.plot[0] - u(20), self.plot[2] + u(20) - tw))
        ty = int(hy - u(30) - th)
        tip_a = clamp(phase(t, SWEEP) * 6) * (1 - clamp((t - SWEEP[1] - 0.6) / 0.4))
        if tip_a > 0.02:
            k.pill(img, (tx, ty, tx + tw, ty + th), fill=k.mix(k.BG, (64, 22, 32), tip_a),
                   stroke=k.mix(k.BG, k.STROKE_HI, tip_a), stroke_w=1.5)
            k.draw_text(img, (tx + tw / 2, ty + th / 2 + 1), tip, self.tipfont, k.mix(k.BG, k.TEXT, tip_a), anchor="mm")

    def _hero(self, img, t, c) -> None:
        u = self.u
        x0, y0, x1, y1 = self.hero_box
        if t < INTRO[0] + 0.3:
            return
        shown = int(round(self._at(self.cum, c)))
        flare = math.exp(-((t - SWEEP[1] - 0.15) / 0.25) ** 2)
        k.hero(img, (x0 + u(28), y0 + u(112)), num(shown), u(62), glow_opacity=round(0.55 + 0.4 * flare, 2))
        cap_a = clamp((t - SWEEP[1]) / 0.5)
        if cap_a > 0:
            if self.busiest is not None:
                cap = f"peak {num(self.days[self.busiest])} · {self.full[self.busiest]}"
                k.draw_text(img, (x0 + u(32), y0 + u(144)), cap, k.font("medium", u(17)),
                            k.mix((40, 16, 20), (214, 160, 172), cap_a))
            side = alpha_layer(self.side_layer, cap_a)
            img.paste(side, (int((1 - cap_a) * u(24)), y0), side)
        light_sweep(img, self.hero_box, self.hero_mask, phase(t, (SWEEP[1] + 0.2, SWEEP[1] + 1.3)))

    def _race(self, img, t, f) -> None:
        if not self.members:
            k.draw_text(img, (self.row_x, self.row_y0 + u_(self, 40)), "no messages yet", k.font("medium", self.u(26)),
                        k.TEXT_2)
            return
        u = self.u
        pos, vals, leader, lift, order = self.row_pos[f]
        step = self.row_h + self.row_gap
        for j in order:  # rows gaining places are drawn last (on top)
            m = self.members[j]
            p = ease_out((t - INTRO[0] - 0.5 - 0.09 * j) / 0.7)
            if p <= 0:
                continue
            x = self.row_x + int((1 - p) * -u(120)) + int(lift[j] * u(14))
            y = self.row_y0 + int(round(pos[j] * step))
            is_lead = j == leader and t > SWEEP[0] + 0.2
            if is_lead:
                lay = alpha_layer(self.lead, p)
                img.paste(lay, (x - self.lead_pad, y - self.lead_pad), lay)
            else:
                lay = alpha_layer(self.plate, p)
                img.paste(lay, (x, y), lay)
            av = alpha_layer(m["av"], p)
            img.paste(av, (x + u(8), y + (self.row_h - self.av_d) // 2), av)
            nm = alpha_layer(m["name_img"], p)
            img.paste(nm, (x + self.bar_x, y + u(3)), nm)
            frac = vals[j] / self.final_max
            bw = int(self.bar_max * frac)
            bh = u(8)
            by = y + self.row_h - u(16)
            img.paste((58, 24, 32), (x + self.bar_x, by), hpill_mask(self.bar_max, bh))
            if bw >= bh:
                col = k.ACCENT if is_lead else k.ACCENT_DIM
                if is_lead:
                    img.paste(col, (x + self.bar_x - u(6), by - u(6)), _bar_glow(bw + u(12), bh + u(12), u(5)))
                img.paste(col, (x + self.bar_x, by), hpill_mask(bw, bh))
            k.draw_text(img, (x + self.row_w - u(20), y + self.row_h // 2 + u(8)), num(int(round(vals[j]))),
                        self.vfont, k.TEXT if is_lead else k.TEXT_2, anchor="rs")
            if is_lead:
                light_sweep(img, (x, y, x + self.row_w, y + self.row_h), k.round_mask(self.row_w, self.row_h, None),
                            phase(t, (SWEEP[1] + 0.35, SWEEP[1] + 1.15)), 0.3)


@lru_cache(maxsize=2)
def _orb_mask(d: int) -> Image.Image:
    return _dot_glow(d // 3, d / 9).resize((d, d), Image.BILINEAR)


@lru_cache(maxsize=8)
def _beam(w: int, h: int, blur: int) -> Image.Image:
    strip = Image.new("L", (1, h))
    strip.putdata([int(200 * (1 - y / h) ** 1.5) for y in range(h)])
    core = strip.resize((w, h))
    m = Image.new("L", (w + 4 * blur, h), 0)
    m.paste(core, (2 * blur, 0))
    soft = m.filter(ImageFilter.GaussianBlur(blur))
    return ImageChops.lighter(soft, m)


def u_(scene: Replay, v: float) -> int:
    return scene.u(v)


def _bar_glow(w: int, h: int, blur: int) -> Image.Image:
    # quantise the width so the cache stays small while the bar grows
    return _bar_glow_q(max(h, w // 8 * 8), h, blur)


@lru_cache(maxsize=160)
def _bar_glow_q(w: int, h: int, blur: int) -> Image.Image:
    m = Image.new("L", (w, h), 0)
    m.paste(hpill_mask(w - 2 * blur, h - 2 * blur), (blur, blur))
    return m.filter(ImageFilter.GaussianBlur(blur)).point(k._alpha_lut(0.7))


def _zoom(img: Image.Image, z: float) -> Image.Image:
    if z <= 1.001:
        return img
    w, h = img.size
    cw, ch = w / z, h / z
    return img.resize((w, h), Image.BILINEAR, box=((w - cw) / 2, (h - ch) / 2, (w + cw) / 2, (h + ch) / 2))


def _iris(a: Image.Image, b: Image.Image, p: float, u) -> Image.Image:
    """Soft circle opening from the centre reveals ``b``; a hot rim rides the edge."""
    w, h = a.size
    q = 4
    r = p * math.hypot(w, h) / 2 / q
    m = Image.new("L", (w // q, h // q), 0)
    cx, cy = w / 2 / q, h / 2 / q
    ImageDraw.Draw(m).ellipse((cx - r, cy - r, cx + r, cy + r), fill=255)
    rim = Image.new("L", m.size, 0)
    ImageDraw.Draw(rim).ellipse((cx - r, cy - r, cx + r, cy + r), outline=255, width=3)
    m = m.filter(ImageFilter.GaussianBlur(3)).resize((w, h), Image.BILINEAR)
    rim = rim.filter(ImageFilter.GaussianBlur(2)).resize((w, h), Image.BILINEAR)
    out = Image.composite(b, a, m)
    out.paste(HOT, (0, 0), rim.point(k._alpha_lut(round(0.9 * (1 - p), 2))))
    return out


def _wipe(a: Image.Image, b: Image.Image, p: float, u) -> Image.Image:
    """Diagonal wipe left -> right with a light streak on the leading edge."""
    w, h = a.size
    q = 4
    sw, sh = w // q, h // q
    slant = sh * 0.45
    x = -slant - 20 + p * (sw + 2 * slant + 40)
    m = Image.new("L", (sw, sh), 0)
    ImageDraw.Draw(m).polygon([(0, 0), (x + slant, 0), (x - slant, sh), (0, sh)], fill=255)
    streak = Image.new("L", (sw, sh), 0)
    ImageDraw.Draw(streak).line([(x + slant, 0), (x - slant, sh)], fill=255, width=4)
    m = m.filter(ImageFilter.GaussianBlur(2)).resize((w, h), Image.BILINEAR)
    streak = streak.filter(ImageFilter.GaussianBlur(4)).resize((w, h), Image.BILINEAR)
    out = Image.composite(b, a, m)
    out.paste((255, 214, 222), (0, 0), streak)
    return out


# ---------------------------------------------------------------------- encode


def ffmpeg_bin() -> str:
    return os.environ.get("FFMPEG_BIN") or shutil.which("ffmpeg") or "ffmpeg"


def render_replay(title: str, data: Mapping, group_photo, photos: Sequence, out_path: str,
                  width: int | None = None, fps: int | None = None, progress=None) -> str:
    """Render the silent MP4 to ``out_path`` (blocking; call it in a thread)."""
    width = width or _env_int("BEHANC_MOTION_WIDTH", 960, 640, 1920)
    fps = fps or _env_int("BEHANC_MOTION_FPS", 20, 12, 30)
    scene = Replay(title, data, group_photo, photos, width=width, fps=fps)
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{scene.W}x{scene.H}", "-r", str(fps), "-i", "-", "-an",
           "-c:v", "libx264", "-preset", "ultrafast", "-tune", "animation", "-crf", "26", "-threads", "0", "-maxrate", "3M",
           "-bufsize", "6M", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for f in range(scene.frames):
            proc.stdin.write(scene.frame(f).tobytes())
            if progress is not None and f % 10 == 0:
                progress(f / scene.frames)
        proc.stdin.close()
        err = proc.stderr.read()
        if proc.wait(timeout=60) != 0:
            raise RuntimeError(f"ffmpeg failed: {err[-300:].decode(errors='replace')}")
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return out_path
