"""Render bot/assets/coin/{cara,coroa}.webm (HEADS/TAILS video stickers). Run once offline."""
import math, subprocess, sys, tempfile
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageChops

ROOT = Path(__file__).resolve().parents[1]
FONT = str(ROOT / 'assets/fonts/Inter-Bold.otf')
S, SS = 512, 2               # output size, supersample
R = 200                      # coin radius at output scale
RED = (232, 54, 90)

def radial(size, inner, outer, cx=0.38, cy=0.32):
    img = Image.new('RGB', (size, size))
    px = img.load()
    for y in range(size):
        for x in range(size):
            d = min(1, math.hypot(x / size - cx, y / size - cy) / 0.95)
            px[x, y] = tuple(int(a + (b - a) * d) for a, b in zip(inner, outer))
    return img

def engrave(layer, xy, text, font, anchor='mm'):
    d = ImageDraw.Draw(layer)
    x, y = xy
    d.text((x - 3, y - 3), text, font=font, fill=(10, 4, 7, 255), anchor=anchor)
    d.text((x + 2, y + 2), text, font=font, fill=(255, 190, 200, 170), anchor=anchor)
    d.text((x, y), text, font=font, fill=RED + (255,), anchor=anchor)

def face(label, glyph):
    n = S * SS; c = n // 2; r = R * SS
    out = Image.new('RGBA', (n, n), (0, 0, 0, 0))
    # red glow
    glow = Image.new('RGBA', (n, n), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((c - r - 10*SS, c - r - 10*SS, c + r + 10*SS, c + r + 10*SS), fill=RED + (150,))
    out.alpha_composite(glow.filter(ImageFilter.GaussianBlur(18 * SS)))
    small = 128
    def disc(rad, inner, outer):
        g = radial(small, inner, outer).resize((2 * rad, 2 * rad), Image.BICUBIC).convert('RGBA')
        m = Image.new('L', (2 * rad, 2 * rad), 0)
        ImageDraw.Draw(m).ellipse((0, 0, 2 * rad - 1, 2 * rad - 1), fill=255)
        g.putalpha(m); out.alpha_composite(g, (c - rad, c - rad))
    disc(r, (235, 235, 240), (70, 70, 80))              # silver rim
    disc(int(r * 0.90), (40, 40, 46), (150, 150, 160))  # bevel (inverted)
    disc(int(r * 0.86), (74, 22, 36), (20, 6, 12))      # wine field
    d = ImageDraw.Draw(out)
    ri = int(r * 0.76)
    d.ellipse((c - ri, c - ri, c + ri, c + ri), outline=RED + (230,), width=3 * SS)
    for i in range(40):  # dotted ring
        a = i / 40 * 2 * math.pi; rr = r * 0.81
        x, y = c + rr * math.cos(a), c + rr * math.sin(a)
        d.ellipse((x - 2.2*SS, y - 2.2*SS, x + 2.2*SS, y + 2.2*SS), fill=(200, 200, 210, 220))
    engrave(out, (c, c - 18 * SS), glyph, ImageFont.truetype(FONT, 150 * SS))
    engrave(out, (c, c + 92 * SS), label, ImageFont.truetype(FONT, 34 * SS))
    # specular sheen
    sh = Image.new('RGBA', (n, n), (0, 0, 0, 0))
    ImageDraw.Draw(sh).ellipse((c - r*0.9, c - r*0.95, c + r*0.3, c - r*0.1), fill=(255, 255, 255, 38))
    sh = sh.filter(ImageFilter.GaussianBlur(30 * SS))
    m = Image.new('L', (n, n), 0); ImageDraw.Draw(m).ellipse((c - r, c - r, c + r, c + r), fill=255)
    sh.putalpha(ImageChops.multiply(sh.getchannel('A'), m))
    out.alpha_composite(sh)
    return out.resize((S, S), Image.LANCZOS)

def frames(win, lose, n=75, hold=18):
    spin = n - hold
    half_turns = 9                           # odd: starts on the losing face
    for i in range(n):
        t = min(1, i / spin)
        e = 1 - (1 - t) ** 3                 # ease-out cubic
        ang = (1 - e) * half_turns * math.pi
        cs = math.cos(ang)
        img = win if cs >= 0 else lose
        w = max(6, int(S * abs(cs)))
        lift = int(70 * math.sin(math.pi * min(1, t * 1.05)))   # toss arc
        sc = 1 + 0.12 * math.sin(math.pi * t)
        h = int(S * sc); w = max(6, int(w * sc))
        f = Image.new('RGBA', (S, S), (0, 0, 0, 0))
        piece = img.resize((w, h), Image.BILINEAR)
        if abs(cs) < 0.25:                   # coin edge
            edge = Image.new('RGBA', (w, h), (0, 0, 0, 0))
            ImageDraw.Draw(edge).rounded_rectangle((0, h//2 - int(R*sc), w - 1, h//2 + int(R*sc)), radius=w//2, fill=(150, 150, 160, 255))
            piece = Image.alpha_composite(edge, piece)
        f.alpha_composite(piece, ((S - w) // 2, (S - h) // 2 - lift))
        yield f

def main():
    faces = {'cara': face('HEADS', 'H'), 'coroa': face('TAILS', 'T')}
    outdir = ROOT / 'bot/assets/coin'
    for side, other in (('cara', 'coroa'), ('coroa', 'cara')):
        with tempfile.TemporaryDirectory() as tmp:
            for i, f in enumerate(frames(faces[side], faces[other])):
                f.save(f'{tmp}/{i:03d}.png')
            subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-framerate', '30', '-i', f'{tmp}/%03d.png',
                            '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuva420p', '-b:v', '0', '-crf', '38',
                            '-deadline', 'good', '-an', str(outdir / f'{side}.webm')], check=True)
        faces[side].save(f'/tmp/coin_{side}.png')
if __name__ == '__main__':
    main()
