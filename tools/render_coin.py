"""Render bot/assets/coin/{cara,coroa}.webm: premium 3D metal coin flip (VP9 alpha sticker).
Ray-casts a real coin (two faces + reeded edge) with per-pixel normal-mapped lighting. Run once offline."""
import math, subprocess, tempfile
from pathlib import Path
import numpy as np, cv2
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
FONT = str(ROOT / 'assets/fonts/Inter-Bold.otf')
S, SS, T = 512, 2, 1024          # output size, supersample, face texture size
RAD = 0.86                       # coin radius as fraction of half frame
HALF = 0.075                     # half thickness (coin radii)
rng = np.random.default_rng(812)

def grid():
    v = (np.arange(T) + 0.5) / T * 2 - 1
    x, y = np.meshgrid(v, v)
    return x, y, np.hypot(x, y), np.arctan2(y, x)

def pil_mask(draw_fn):
    im = Image.new('L', (T, T), 0); draw_fn(ImageDraw.Draw(im), im)
    return np.asarray(im, np.float32) / 255

def px(u): return (u + 1) / 2 * T

def arc_text(d, im, text, radius, center_deg, size, bottom=False):
    font = ImageFont.truetype(FONT, size)
    steps = [(font.getlength(c) + size * 0.14) / (radius * T / 2) * 180 / math.pi for c in text]
    sgn = 1 if bottom else -1                      # top arc runs clockwise, bottom counter-clockwise
    ang = center_deg - sgn * sum(steps) / 2
    for c, st in zip(text, steps):
        a = ang + sgn * st / 2
        ch = Image.new('L', (size * 2, size * 2), 0)
        ImageDraw.Draw(ch).text((size, size), c, font=font, fill=255, anchor='mm')
        ch = ch.rotate((a + 90) if bottom else (a - 90), resample=Image.BICUBIC)
        cx = px(radius * math.cos(math.radians(a))); cy = px(-radius * math.sin(math.radians(a)))
        im.paste(255, (int(cx - size), int(cy - size)), ch)
        ang += sgn * st

def laurel(d, im):
    for side in (-1, 1):
        for i in range(11):
            t = i / 10
            a = math.radians(-90 + side * (22 + t * 118))       # from bottom up each side
            r = 0.60
            cx, cy = r * math.cos(a), -r * math.sin(a)
            tang = a + side * math.pi / 2
            for k, off in ((1, 0.055), (-1, -0.05)):
                la = tang + k * side * 0.65
                lx, ly = cx + off * math.cos(a), cy - off * math.sin(a)
                L = (0.075 - 0.025 * t) * T / 2; W = L * 0.38
                ang = -math.degrees(la)
                pts = cv2.ellipse2Poly((int(px(lx)), int(px(ly))), (int(L), int(W)), int(ang), 0, 360, 4)
                d.polygon([tuple(p) for p in pts], fill=255)
        # stem
        pts = []
        for i in range(40):
            a = math.radians(-90 + side * (18 + i / 39 * 122))
            pts.append((px(0.60 * math.cos(a)), px(-0.60 * math.sin(a))))
        d.line(pts, fill=255, width=7)

def crown_b(d, im):
    f = ImageFont.truetype(FONT, 330)
    d.text((T / 2 + 4, T / 2 + 40), 'B', font=f, fill=255, anchor='mm')

def crown_shape(d, im):
    y0, y1, x0, x1 = px(-0.50), px(-0.33), px(-0.20), px(0.20)
    xm = (x0 + x1) / 2
    d.polygon([(x0, y1), (x0 - 6, y0 + 22), (x0 + 50, y0 + 58), (xm, y0), (x1 - 50, y0 + 58), (x1 + 6, y0 + 22), (x1, y1)], fill=255)
    for cx, cy in ((x0 - 6, y0 + 18), (xm, y0 - 6), (x1 + 6, y0 + 18)):
        d.ellipse((cx - 13, cy - 13, cx + 13, cy + 13), fill=255)

def shield(d, im, inset=0):
    w, top, mid, tip = 0.30 - inset, -0.38 + inset, 0.05, 0.44 - inset * 1.6
    pts = [(-w, top), (w, top), (w, mid)]
    for i in range(1, 21):
        t = i / 20
        pts.append((w * (1 - t) ** 1.15 * math.cos(t * 0.6), mid + (tip - mid) * math.sin(t * math.pi / 2)))
    pts += [(-x, y) for x, y in reversed(pts[3:-1])] + [(-w, mid)]
    d.polygon([(px(x), px(y)) for x, y in pts], fill=255)

def star(d, im, r=0.22, cy=0.0):
    pts = []
    for i in range(10):
        a = -math.pi / 2 + i * math.pi / 5
        rr = r if i % 2 == 0 else r * 0.42
        pts.append((px(rr * math.cos(a)), px(cy + rr * math.sin(a))))
    d.polygon(pts, fill=255)

def blur(a, s): return cv2.GaussianBlur(a, (0, 0), s)

def face(kind):
    x, y, r, th = grid()
    H = np.zeros((T, T), np.float32)
    # rounded raised rim + inner bevel step
    t = np.clip((r - 0.865) / 0.135, 0, 1)
    H += np.where(r > 0.865, 0.034 * np.clip(1 - ((t - 0.4) / 0.6) ** 2, 0, 1) + 0.006, 0)
    # bead ring
    beads = pil_mask(lambda d, im: [d.ellipse((px(0.835 * math.cos(a)) - 6, px(0.835 * math.sin(a)) - 6,
                                                px(0.835 * math.cos(a)) + 6, px(0.835 * math.sin(a)) + 6), fill=255)
                                     for a in np.linspace(0, 2 * math.pi, 72, endpoint=False)])
    H += 0.010 * blur(beads, 2.5) ** 0.6
    # text band plateau with grooves
    band = ((r > 0.665) & (r < 0.80)).astype(np.float32)
    H += 0.006 * blur(band, 1.5)
    label = 'HEADS' if kind == 'heads' else 'TAILS'
    txt = pil_mask(lambda d, im: (arc_text(d, im, label, 0.735, 90, 62),
                                  arc_text(d, im, 'BEHANC', 0.735, -90, 48, bottom=True),
                                  [star_at(d, a) for a in (162, 18, 198, 342)]))
    H -= 0.009 * blur(txt, 1.2)
    lau = pil_mask(laurel)
    H += 0.016 * blur(lau, 3) + 0.006 * blur(lau, 1)
    enamel = np.zeros((T, T), np.float32)
    if kind == 'heads':
        b = pil_mask(crown_b); cr = pil_mask(crown_shape)
        em = np.clip(b + cr, 0, 1)
        outline = np.clip(cv2.dilate(em, np.ones((19, 19), np.uint8)), 0, 1)
        H += 0.022 * blur(outline, 3)                       # raised metal frame
        enamel = blur(em, 1.0)
        H += 0.004 * enamel
    else:
        sh = pil_mask(lambda d, im: shield(d, im)); inner = cv2.erode(sh, np.ones((29, 29), np.uint8))
        st = pil_mask(lambda d, im: star(d, im, 0.20, 0.02))
        H += 0.022 * blur(sh, 3)
        enamel = blur(np.clip(inner - cv2.dilate(st, np.ones((13, 13), np.uint8)), 0, 1), 1.0)
        H -= 0.004 * enamel
        # faceted raised star: height grows toward centre lines
        H += st * (0.012 + 0.016 * blur(st, 14))
    # brushed concentric grain + micro noise (anisotropic)
    grain = np.interp(r * 900, np.arange(1000), rng.normal(0, 1, 1000)).astype(np.float32)
    H += 0.00012 * grain + 0.00004 * blur(rng.normal(0, 1, (T, T)).astype(np.float32), 0.7)
    ao = np.clip(1 - (blur(H, 10) - H) * 40, 0.45, 1)
    gy, gx = np.gradient(H, 2 / T)
    n = np.dstack([-gx, -gy, np.ones_like(H)]); n /= np.linalg.norm(n, axis=2, keepdims=True)
    return dict(n=n.astype(np.float32), ao=ao.astype(np.float32), en=np.clip(enamel, 0, 1).astype(np.float32))

def star_at(d, deg):
    a = math.radians(deg); cx, cy = 0.735 * math.cos(a), -0.735 * math.sin(a)
    pts = []
    for i in range(10):
        b = -math.pi / 2 + i * math.pi / 5; rr = 0.028 if i % 2 == 0 else 0.012
        pts.append((px(cx + rr * math.cos(b)), px(cy + rr * math.sin(b))))
    d.polygon(pts, fill=255)

TINT = {'heads': np.array([0.78, 0.80, 0.86], np.float32), 'tails': np.array([1.00, 0.66, 0.50], np.float32)}
ENAMEL = np.array([0.62, 0.04, 0.14], np.float32)     # #e8365a family, deep crimson

def env(R):
    rx, ry, rz = R[..., 0], R[..., 1], R[..., 2]
    d = rx * 0.62 - ry * 0.78                          # diagonal studio strip (top-left -> bottom-right)
    e = 0.16 + 0.10 * (-ry * 0.5 + 0.5)
    e += 1.15 * np.exp(-((d - 0.18) / 0.16) ** 2) + 0.55 * np.exp(-((d + 0.55) / 0.22) ** 2)
    e += 0.9 * np.exp(-(((rx + 0.45) ** 2 + (ry + 0.55) ** 2) / 0.05)) * (rz > 0)
    return e

def sample(tex, u, v):
    mx = ((u + 1) / 2 * T - 0.5).astype(np.float32); my = ((v + 1) / 2 * T - 0.5).astype(np.float32)
    return cv2.remap(tex, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

N = S * SS
_c = (np.arange(N) + 0.5) / N * 2 - 1
WX, WY = np.meshgrid(_c / RAD, _c / RAD)

def render(ang, faces):
    ca, sa = math.cos(ang), math.sin(ang)
    # local ray (rotation about X): origin (x, y, 5) dir (0,0,-1) -> local via Rx(-ang)
    Oy = WY * ca + 5 * sa; Oz = -WY * sa + 5 * ca
    Dy, Dz = -sa, -ca
    with np.errstate(divide='ignore', invalid='ignore'):
        s1 = (HALF - Oz) / Dz; s2 = (-HALF - Oz) / Dz
        cap_in = np.minimum(s1, s2); cap_out = np.maximum(s1, s2)
        if abs(Dz) < 1e-9:
            cap_in = np.where(np.abs(Oz) <= HALF, -1e9, 1e9); cap_out = -cap_in
        q = 1 - WX ** 2
        if abs(Dy) < 1e-9:
            ok = (q >= 0) & (Oy ** 2 <= q)
            cyl_in = np.where(ok, -1e9, 1e9); cyl_out = -cyl_in
        else:
            sq = np.sqrt(np.maximum(q, 0))
            a1 = (-sq - Oy) / Dy; a2 = (sq - Oy) / Dy
            cyl_in = np.where(q >= 0, np.minimum(a1, a2), 1e9); cyl_out = np.where(q >= 0, np.maximum(a1, a2), -1e9)
    sin_ = np.maximum(cap_in, cyl_in); sout = np.minimum(cap_out, cyl_out)
    hit = sin_ < sout
    on_cap = cap_in >= cyl_in
    Py = Oy + sin_ * Dy; Pz = Oz + sin_ * Dz
    front = Pz > 0
    col = np.zeros((N, N, 3), np.float32)
    nrm = np.zeros((N, N, 3), np.float32)
    tint = np.zeros((N, N, 3), np.float32); ao = np.ones((N, N), np.float32); en = np.zeros((N, N), np.float32)
    for kind, sel, sgn in (('heads', on_cap & front & hit, 1), ('tails', on_cap & ~front & hit, -1)):
        if not sel.any(): continue
        f = faces[kind]
        u = WX
        v = Py if sgn > 0 else -Py
        nn = sample(f['n'], u, v); a = sample(f['ao'], u, v); e = sample(f['en'], u, v)
        ln = np.dstack([nn[..., 0], nn[..., 1] * sgn, nn[..., 2] * sgn])
        nrm[sel] = ln[sel]; ao[sel] = a[sel]; en[sel] = e[sel]; tint[sel] = TINT[kind]
    edge = hit & ~on_cap
    if edge.any():
        phi = np.arctan2(Py, WX)
        reed = 0.25 * np.sin(phi * 90)
        ex, ey = np.cos(phi), np.sin(phi)
        ln = np.dstack([ex - reed * ey, ey + reed * ex, np.zeros_like(ex)])
        nrm[edge] = ln[edge]
        mix = np.clip((Pz / HALF + 1) / 2, 0, 1)[..., None]
        tt = TINT['tails'] * (1 - mix) + TINT['heads'] * mix
        tint[edge] = (tt * 0.82)[edge]; ao[edge] = 0.8
    nrm /= np.maximum(np.linalg.norm(nrm, axis=2, keepdims=True), 1e-6)
    # local -> world (Rx(ang))
    wy = nrm[..., 1] * ca - nrm[..., 2] * sa; wz = nrm[..., 1] * sa + nrm[..., 2] * ca
    W = np.dstack([nrm[..., 0], -wy, wz])                 # image y grows downward
    Rv = np.dstack([2 * W[..., 2] * W[..., 0], 2 * W[..., 2] * W[..., 1], 2 * W[..., 2] ** 2 - 1])
    E = env(Rv)
    diff = np.clip(W[..., 0] * -0.45 + W[..., 1] * -0.55 + W[..., 2] * 0.7, 0, 1)
    metal = tint * (0.12 + E[..., None] * 0.95) * ao[..., None] + 0.06 * diff[..., None]
    spec = np.clip(E - 0.9, 0, None) ** 1.5
    enam = ENAMEL * (0.35 + 0.85 * diff[..., None]) * ao[..., None] + 0.55 * spec[..., None]
    col = metal * (1 - en[..., None]) + enam * en[..., None]
    col = col / (1 + col * 0.35)                          # soft tonemap
    rgb = np.clip(col ** (1 / 1.2) * 255, 0, 255)
    alpha = hit.astype(np.float32) * 255
    img = np.dstack([rgb * hit[..., None], alpha]).astype(np.float32)
    img = cv2.resize(img, (S, S), interpolation=cv2.INTER_AREA)
    rgbp = img[..., :3] / np.maximum(img[..., 3:] / 255, 1e-3)   # un-premultiply
    return np.dstack([np.clip(rgbp, 0, 255), img[..., 3:]]).astype(np.uint8)

SPIN, HOLD, TURNS = 60, 24, 6

def angles(side):
    end = 0.0 if side == 'cara' else math.pi
    for i in range(SPIN + HOLD):
        t = min(1, i / SPIN)
        e = 1 - (1 - t) ** 4
        yield end + (1 - e) * TURNS * math.pi + (0.12 * (1 - e) if t < 1 else 0)

def main():
    faces = {k: face(k) for k in ('heads', 'tails')}
    outdir = ROOT / 'bot/assets/coin'
    for side in ('cara', 'coroa'):
        with tempfile.TemporaryDirectory() as tmp:
            prev = None
            for i, a in enumerate(angles(side)):
                # light motion blur while spinning fast
                fr = render(a, faces).astype(np.float32)
                if False:
                    fr = (fr + render((a + prev) / 2, faces)) / 2
                prev = a
                Image.fromarray(fr.astype(np.uint8), 'RGBA').save(f'{tmp}/{i:03d}.png')
            subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-framerate', '30', '-i', f'{tmp}/%03d.png',
                            '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuva420p', '-b:v', '0', '-crf', '50',
                            '-deadline', 'good', '-an', str(outdir / f'{side}.webm')], check=True)
            for k in (0, 12, 30, SPIN + HOLD - 1):
                Image.open(f'{tmp}/{k:03d}.png').save(f'/tmp/coin_{side}_{k}.png')

if __name__ == '__main__':
    main()
