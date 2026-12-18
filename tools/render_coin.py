"""Render the /cf coin stickers (offline, dev machine only; the bot never runs this).

    python3 scripts/render_coin.py [out_dir] [--preview DIR]

Draws one two-tone coin (gold heads with the Behanc eye, silver tails with a
crown, wine enamel inlays, reeded edge) by ray casting a real cylinder, then
encodes 512x512 VP9 video stickers (alpha, 30 fps, under 256 KB).
Needs numpy, Pillow, the Inter font and ffmpeg with libvpx-vp9.
"""
from __future__ import annotations

import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
FONT = '/usr/share/fonts/opentype/inter/Inter-ExtraBold.otf'
T = 1536            # face texture size
SS = 2              # supersampling
OUT = 512
FPS = 30
DUR = 2.5
HALF = 0.075        # coin half thickness (radius 1)
DOME = 0.42         # slight convex face so the sheen sweeps across it
RELIEF = 0.018      # relief depth used for normals
GOLD = np.array([1.00, 0.72, 0.22], np.float32)
SILVER = np.array([0.93, 0.95, 0.98], np.float32)
WINE = np.array([0.42, 0.03, 0.10], np.float32)


# ---------------------------------------------------------------- textures
def blur(a: np.ndarray, sigma: float) -> np.ndarray:
    n = a.shape[0]
    f = np.fft.fftfreq(n).astype(np.float32)
    g = np.exp(-2 * (math.pi * sigma * f) ** 2)
    return np.real(np.fft.ifft2(np.fft.fft2(a) * g[:, None] * g[None, :])).astype(np.float32)


def mask(draw_fn) -> np.ndarray:
    img = Image.new('L', (T, T), 0)
    draw_fn(ImageDraw.Draw(img), img)
    return np.asarray(img, np.float32) / 255.0


def px(v: float) -> float:
    return (v + 1) / 2 * (T - 1)


def arc_text(img: Image.Image, text: str, radius: float, size: int, top: bool, spacing: float):
    font = ImageFont.truetype(FONT, size)
    widths = [font.getlength(ch) for ch in text]
    total = sum(widths) + spacing * (len(text) - 1)
    r = px(radius) - px(0)
    ang = -total / 2 / r
    c = px(0)
    for ch, w in zip(text, widths):
        mid = ang + (w / 2) / r
        tile = Image.new('L', (size * 2, size * 2), 0)
        ImageDraw.Draw(tile).text((size, size), ch, font=font, fill=255, anchor='mm')
        if top:
            rot = tile.rotate(-math.degrees(mid), resample=Image.BICUBIC)
            x, y = c + r * math.sin(mid), c - r * math.cos(mid)
        else:
            rot = tile.rotate(math.degrees(mid), resample=Image.BICUBIC)
            x, y = c + r * math.sin(mid), c + r * math.cos(mid)
        img.paste(255, (int(x - size), int(y - size)), rot)
        ang += (w + spacing) / r


def eye(d: ImageDraw.ImageDraw, part: str):
    c = px(0)
    s = px(0.5) - c
    if part == 'lids':
        # almond outline: two arcs
        pts_top, pts_bot = [], []
        for i in range(81):
            t = -1 + 2 * i / 80
            yv = 0.36 * (1 - t * t) ** 0.85
            pts_top.append((c + t * 1.02 * s, c - yv * s))
            pts_bot.append((c + t * 1.02 * s, c + yv * s * 0.92))
        d.polygon(pts_top + pts_bot[::-1], fill=255)
    elif part == 'white':
        pts_top, pts_bot = [], []
        for i in range(81):
            t = -1 + 2 * i / 80
            yv = 0.36 * (1 - t * t) ** 0.85 - 0.075
            pts_top.append((c + t * 0.90 * s, c - max(yv, 0) * s))
            pts_bot.append((c + t * 0.90 * s, c + max(yv, 0) * s * 0.92))
        d.polygon(pts_top + pts_bot[::-1], fill=255)
    elif part == 'iris':
        r = 0.255 * s
        d.ellipse((c - r, c - r, c + r, c + r), fill=255)
    elif part == 'pupil':
        r = 0.105 * s
        d.ellipse((c - r, c - r, c + r, c + r), fill=255)
    elif part == 'rays':
        for k in range(-4, 5):
            a = math.radians(k * 17)
            r0, r1, w = 0.50 * s, (0.74 - 0.025 * abs(k)) * s, 0.032 * s
            dx, dy = math.sin(a), -math.cos(a)
            nx, ny = -dy, dx
            p0 = (c + dx * r0, c - 0.04 * s + dy * r0)
            p1 = (c + dx * r1, c - 0.04 * s + dy * r1)
            d.polygon([(p0[0] + nx * w, p0[1] + ny * w), (p1[0], p1[1]), (p0[0] - nx * w, p0[1] - ny * w)], fill=255)
        for k in (-1, 0, 1):  # three small drops under the eye
            a = math.radians(k * 22)
            x, y = c + math.sin(a) * 0.56 * s, c + math.cos(a) * 0.56 * s
            r = 0.035 * s
            d.ellipse((x - r, y - r, x + r, y + r), fill=255)


def crown(d: ImageDraw.ImageDraw, part: str):
    c = px(0)
    s = px(0.5) - c
    X = lambda v: c + v * s
    Y = lambda v: c + v * s
    if part == 'body':
        pts = [(-0.62, 0.22), (-0.70, -0.30), (-0.36, -0.02), (-0.20, -0.46), (0.0, -0.10),
               (0.20, -0.46), (0.36, -0.02), (0.70, -0.30), (0.62, 0.22)]
        d.polygon([(X(a), Y(b)) for a, b in pts], fill=255)
        d.rounded_rectangle((X(-0.66), Y(0.26), X(0.66), Y(0.44)), radius=0.04 * s, fill=255)
        for a, b, r in ((-0.70, -0.36, 0.065), (-0.20, -0.53, 0.07), (0.20, -0.53, 0.07), (0.70, -0.36, 0.065), (0.0, -0.20, 0.06)):
            d.ellipse((X(a - r), Y(b - r), X(a + r), Y(b + r)), fill=255)
    elif part == 'jewels':
        for a in (-0.38, 0.0, 0.38):
            r = 0.055
            d.ellipse((X(a - r), Y(0.35 - r * 0.8), X(a + r), Y(0.35 + r * 0.8)), fill=255)
    elif part == 'arch':
        d.polygon([(X(-0.12), Y(0.20)), (X(0.0), Y(0.02)), (X(0.12), Y(0.20))], fill=255)
    elif part == 'stars':
        for a in (-0.92, 0.92):
            r = 0.05
            d.polygon([(X(a), Y(0.30 - r * 1.6)), (X(a + r), Y(0.30)), (X(a), Y(0.30 + r * 1.6)), (X(a - r), Y(0.30))], fill=255)


def face(kind: str):
    """Return (gx, gy, enamel_mask, rough, ink) for one face."""
    yy, xx = np.mgrid[0:T, 0:T].astype(np.float32)
    u = xx / (T - 1) * 2 - 1
    v = yy / (T - 1) * 2 - 1
    r = np.sqrt(u * u + v * v)
    th = np.arctan2(v, u)

    h = np.zeros((T, T), np.float32)
    # raised lip with chamfer
    lip = np.clip((r - 0.885) / 0.02, 0, 1) * 1.6
    chamfer = np.clip((r - 0.965) / 0.035, 0, 1)
    h += lip - chamfer * 1.0
    # sunburst in the field
    field = (r < 0.885).astype(np.float32)
    sun = field * 0.016 * np.cos(th * 90) * np.clip((r - 0.12) / 0.2, 0, 1)
    # bead ring
    n = 80
    ang = np.round(th / (2 * math.pi / n)) * (2 * math.pi / n)
    bx, by = 0.845 * np.cos(ang), 0.845 * np.sin(ang)
    dd = np.sqrt((u - bx) ** 2 + (v - by) ** 2)
    h += np.sqrt(np.clip(1 - (dd / 0.016) ** 2, 0, 1)) * 0.55
    # thin inner ring
    h += np.clip(1 - np.abs(r - 0.615) / 0.006, 0, 1) * 0.5

    def text_layer(d, img):
        arc_text(img, 'BEHANC', 0.73, 92, True, 22)
        arc_text(img, 'HEADS' if kind == 'heads' else 'TAILS', 0.73, 74, False, 26)
        for a in (math.pi, 0):
            x, y = px(0.73 * math.cos(a)), px(0.73 * math.sin(a))
            k = 16
            d.polygon([(x, y - k), (x + k, y), (x, y + k), (x - k, y)], fill=255)

    txt = mask(text_layer)
    h += blur(txt, 2.2) * 0.75

    enamel = np.zeros((T, T), np.float32)
    ink = np.zeros((T, T), np.float32)
    if kind == 'heads':
        lids = mask(lambda d, i: eye(d, 'lids'))
        white = mask(lambda d, i: eye(d, 'white'))
        iris = mask(lambda d, i: eye(d, 'iris'))
        pupil = mask(lambda d, i: eye(d, 'pupil'))
        rays = mask(lambda d, i: eye(d, 'rays'))
        h += blur(rays, 3) * 0.9
        h += blur(lids, 3) * 1.1 - blur(white, 3) * 0.55
        dome = np.sqrt(np.clip(1 - (r / 0.1275) ** 2, 0, 1))
        h += iris * (0.25 + 0.35 * dome) * white
        h -= blur(pupil, 2) * 0.35
        enamel = blur(iris * white, 1.2)
        ink = blur(pupil, 1.2)
        emb = np.maximum(lids, rays)
    else:
        body = mask(lambda d, i: crown(d, 'body'))
        jewels = mask(lambda d, i: crown(d, 'jewels'))
        arch = mask(lambda d, i: crown(d, 'arch'))
        stars = mask(lambda d, i: crown(d, 'stars'))
        b = blur(body, 3.5)
        h += b * 1.1 + blur(body, 14) * 0.5 - blur(arch, 2.5) * 0.45 + blur(stars, 2) * 0.6
        h += blur(jewels, 2) * 0.25
        enamel = blur(jewels, 1.2)
        emb = np.maximum(body, stars)

    h += sun * (1 - np.clip(blur(emb, 8) * 3, 0, 1))
    h = blur(h, 0.8)
    gy, gx = np.gradient(h)
    scale = (T - 1) / 2 * RELIEF
    gx, gy = gx * scale, gy * scale
    relief = np.clip((h - 0.15) / 0.3, 0, 1) * (r < 0.88)
    rough = 0.30 + 0.45 * relief * (1 - enamel)   # frosted relief, mirror field
    return gx, gy, enamel, rough, ink


# ---------------------------------------------------------------- shading
def env(R, width):
    rx, ry, rz = R
    keys = (
        ((-0.45, 0.75, 0.48), 2.8),
        ((0.85, 0.05, 0.52), 0.9),
        ((0.15, -0.55, 0.82), 0.35),
    )
    out = 0.10 + 0.30 * np.clip(ry, 0, 1) + 0.10 * np.clip(rz, 0, 1)
    for (x, y, z), k in keys:
        n = math.sqrt(x * x + y * y + z * z)
        dp = (rx * x + ry * y + rz * z) / n
        out = out + k * np.exp((dp - 1) / width)
    out = out + 0.45 * np.exp(-((ry - 0.30) / (0.05 + width)) ** 2) * np.clip(rz + 0.3, 0, 1)
    return out


def rot(theta, psi):
    cx, sx = math.cos(theta), math.sin(theta)
    cy, sy = math.cos(psi), math.sin(psi)
    Rx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]], np.float32)
    Ry = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]], np.float32)
    return Ry @ Rx


class Renderer:
    def __init__(self):
        self.faces = {'heads': face('heads'), 'tails': face('tails')}
        n = OUT * SS
        yy, xx = np.mgrid[0:n, 0:n].astype(np.float32)
        self.sx = (xx + 0.5) / n * 2 - 1
        self.sy = -((yy + 0.5) / n * 2 - 1)
        self.D = 9.0

    def render(self, theta, psi, zc, light_shift=0.0):
        n = OUT * SS
        D = self.D
        tanf = 1.22 / D
        dx, dy, dz = self.sx * tanf, self.sy * tanf, -np.ones_like(self.sx)
        norm = np.sqrt(dx * dx + dy * dy + 1)
        dx, dy, dz = dx / norm, dy / norm, dz / norm
        M = rot(theta, psi)
        Mt = M.T
        o = Mt @ np.array([0, 0, D - zc], np.float32)
        lx = Mt[0, 0] * dx + Mt[0, 1] * dy + Mt[0, 2] * dz
        ly = Mt[1, 0] * dx + Mt[1, 1] * dy + Mt[1, 2] * dz
        lz = Mt[2, 0] * dx + Mt[2, 1] * dy + Mt[2, 2] * dz

        inf = np.float32(1e9)
        best = np.full((n, n), inf, np.float32)
        kind = np.zeros((n, n), np.int8)  # 1 top, 2 bottom, 3 side
        with np.errstate(divide='ignore', invalid='ignore'):
            for zc_, k in ((HALF, 1), (-HALF, 2)):
                t = (zc_ - o[2]) / lz
                hx, hy = o[0] + t * lx, o[1] + t * ly
                ok = (t > 0) & (hx * hx + hy * hy <= 1) & (t < best)
                best = np.where(ok, t, best)
                kind = np.where(ok, k, kind)
            a = lx * lx + ly * ly
            b = 2 * (o[0] * lx + o[1] * ly)
            c = o[0] ** 2 + o[1] ** 2 - 1
            disc = b * b - 4 * a * c
            t = (-b - np.sqrt(np.maximum(disc, 0))) / (2 * a)
            hz = o[2] + t * lz
            ok = (disc > 0) & (t > 0) & (np.abs(hz) <= HALF) & (t < best)
            best = np.where(ok, t, best)
            kind = np.where(ok, 3, kind)

        hit = kind > 0
        t = np.where(hit, best, 0)
        px_, py_, pz_ = o[0] + t * lx, o[1] + t * ly, o[2] + t * lz

        nlx = np.zeros_like(px_); nly = np.zeros_like(px_); nlz = np.zeros_like(px_)
        albedo = np.zeros((n, n, 3), np.float32)
        rough = np.full((n, n), 0.3, np.float32)
        enamel = np.zeros((n, n), np.float32)
        ink = np.zeros((n, n), np.float32)
        for k, name, sign in ((1, 'heads', 1), (2, 'tails', -1)):
            sel = kind == k
            if not sel.any():
                continue
            gx, gy, en, rg, ik = self.faces[name]
            u = px_[sel]
            v = -py_[sel] if sign == 1 else py_[sel]
            iu = np.clip(((u + 1) / 2 * (T - 1)).round().astype(np.int32), 0, T - 1)
            iv = np.clip(((v + 1) / 2 * (T - 1)).round().astype(np.int32), 0, T - 1)
            gxs, gys = gx[iv, iu], gy[iv, iu]
            # texture v grows downward; local y grows upward on the heads face
            if sign == 1:
                nx, ny, nz = -gxs, gys, np.ones_like(gxs)
            else:
                nx, ny, nz = -gxs, -gys, -np.ones_like(gxs)
            nlx[sel] = nx + DOME * u
            nly[sel] = ny + DOME * py_[sel]
            nlz[sel] = nz
            albedo[sel] = GOLD if name == 'heads' else SILVER
            rough[sel] = rg[iv, iu]
            enamel[sel] = en[iv, iu]
            ink[sel] = ik[iv, iu]
        side = kind == 3
        if side.any():
            phi = np.arctan2(py_[side], px_[side])
            reed = 0.35 * np.sin(phi * 150)
            nlx[side] = np.cos(phi) - reed * np.sin(phi)
            nly[side] = np.sin(phi) + reed * np.cos(phi)
            zz = pz_[side]
            edge = np.clip(np.abs(zz) / HALF, 0, 1)
            nlz[side] = np.sign(zz) * np.clip((edge - 0.78) / 0.22, 0, 1) * 0.9
            albedo[side] = np.where((zz > 0)[:, None], GOLD * 0.92, SILVER * 0.88)
            rough[side] = 0.25
        nn = np.sqrt(nlx * nlx + nly * nly + nlz * nlz) + 1e-9
        nlx, nly, nlz = nlx / nn, nly / nn, nlz / nn
        Nx = M[0, 0] * nlx + M[0, 1] * nly + M[0, 2] * nlz
        Ny = M[1, 0] * nlx + M[1, 1] * nly + M[1, 2] * nlz
        Nz = M[2, 0] * nlx + M[2, 1] * nly + M[2, 2] * nlz
        dot = dx * Nx + dy * Ny + dz * Nz
        Rx, Ry, Rz = dx - 2 * dot * Nx, dy - 2 * dot * Ny, dz - 2 * dot * Nz
        if light_shift:
            c, s = math.cos(light_shift), math.sin(light_shift)
            Rx, Rz = c * Rx + s * Rz, -s * Rx + c * Rz
        sharp = env((Rx, Ry, Rz), 0.035)
        soft = env((Rx, Ry, Rz), 0.22) * 0.75
        diff = 0.25 + 0.55 * np.clip(-0.4 * Nx + 0.7 * Ny + 0.6 * Nz, 0, 1)
        w = np.clip((rough - 0.12) / 0.55, 0, 1)
        spec = sharp * (1 - w) + (soft * 0.8 + diff * 0.55) * w
        metal = albedo * spec[..., None]
        metal += (np.clip(spec - 1.6, 0, None) * 0.18)[..., None]      # hot spots go white
        fres = 0.04 + 0.5 * (1 + dot) ** 5
        gloss = env((Rx, Ry, Rz), 0.02)
        tint = WINE[None, None] * (1 - ink[..., None]) + 0.02 * ink[..., None]
        enam = tint * (0.35 + 0.9 * diff[..., None]) + (fres * gloss * 0.9)[..., None]
        col = metal * (1 - enamel[..., None]) + enam * enamel[..., None]
        col = 1 - np.exp(-col * 1.55)
        col = np.clip(col, 0, 1) ** (1 / 1.25)
        alpha = hit.astype(np.float32)
        return col * alpha[..., None], alpha

    def frame(self, samples):
        acc = None
        for args in samples:
            c, a = self.render(*args)
            acc = (c, a) if acc is None else (acc[0] + c, acc[1] + a)
        c, a = acc[0] / len(samples), acc[1] / len(samples)
        n = OUT
        c = c.reshape(n, SS, n, SS, 3).mean((1, 3))
        a = a.reshape(n, SS, n, SS).mean((1, 3))
        rgb = np.where(a[..., None] > 1e-4, c / np.maximum(a[..., None], 1e-4), 0)
        out = np.dstack([np.clip(rgb, 0, 1), a]) * 255
        return Image.fromarray(out.round().astype(np.uint8), 'RGBA')


# ---------------------------------------------------------------- motion
def ease_out(x):
    return 1 - (1 - x) ** 3.2


def pose(t, result):
    """theta (flip), psi (tilt), zc (toward camera), light shift at time t."""
    half_turns = 8 if result == 'heads' else 7
    final = half_turns * math.pi
    t0, t1, t2 = 0.16, 1.55, 1.95
    if t < t0:  # small crouch before the toss
        k = math.sin(t / t0 * math.pi)
        return 0.0, 0.0, -0.35 * k, 0.0
    if t < t1:
        x = (t - t0) / (t1 - t0)
        th = final * ease_out(x)
        lift = math.sin(min(x * 1.15, 1) * math.pi)
        return th, 0.38 * (1 - x) ** 1.5, 1.0 * lift, 0.0
    if t < t2:
        x = (t - t1) / (t2 - t1)
        wob = 0.22 * math.exp(-4.0 * x) * math.sin(x * 3.2 * math.pi)
        return final + wob, 0.0, -0.25 * math.sin(x * math.pi) * math.exp(-2 * x), 0.0
    x = (t - t2) / (DUR - t2)
    return final, 0.0, 0.0, 0.0 - 0.55 * math.sin(x * math.pi) * (1 if x < 1 else 0)


def clip_frames(rend, result):
    frames = []
    total = int(DUR * FPS)
    for i in range(total):
        t = i / FPS
        th0 = pose(t, result)[0]
        th1 = pose(t + 0.5 / FPS, result)[0]
        n = 1 if abs(th1 - th0) < 0.05 else min(14, 2 + int(abs(th1 - th0) / 0.06))
        samples = [pose(t + (j / n) * 0.5 / FPS, result) for j in range(n)]
        frames.append(rend.frame(samples))
    return frames


def encode(frames, target: Path):
    with tempfile.TemporaryDirectory() as tmp:
        for i, f in enumerate(frames):
            f.save(f'{tmp}/f{i:03d}.png')
        for crf in (30, 34, 38, 42, 46):
            subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-framerate', str(FPS), '-i', f'{tmp}/f%03d.png',
                            '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuva420p', '-b:v', '0', '-crf', str(crf),
                            '-deadline', 'good', '-cpu-used', '1', '-an', str(target)], check=True)
            if target.stat().st_size <= 250 * 1024:
                return crf
    raise RuntimeError('sticker too big')


def main():
    args = sys.argv[1:]
    preview = None
    if '--preview' in args:
        preview = Path(args[args.index('--preview') + 1])
        del args[args.index('--preview'):args.index('--preview') + 2]
    out = Path(args[0]) if args else ROOT / 'bot' / 'assets' / 'coin'
    out.mkdir(parents=True, exist_ok=True)
    rend = Renderer()
    for result, name in (('heads', 'cara'), ('tails', 'coroa')):
        frames = clip_frames(rend, result)
        crf = encode(frames, out / f'{name}.webm')
        print(name, (out / f'{name}.webm').stat().st_size, 'bytes, crf', crf)
        if preview:
            preview.mkdir(parents=True, exist_ok=True)
            frames[-1].save(preview / f'{name}_final.png')
            strip = Image.new('RGBA', (OUT * 6 // 2, OUT // 2), (40, 6, 16, 255))
            for j, idx in enumerate((3, 12, 20, 30, 45, 60)):
                strip.alpha_composite(frames[idx].resize((OUT // 2, OUT // 2)), (j * OUT // 2, 0))
            strip.save(preview / f'{name}_strip.png')
            if shutil.which('ffmpeg'):
                pass


if __name__ == '__main__':
    main()
