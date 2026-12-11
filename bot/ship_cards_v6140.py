"""MediaGuard /ship artwork. Seamless cubic heart, supersampled contours, stable branding.

Signature deliberately retained for the existing Telegram command. All drawing is
local/offline; the owner-defined image remains controlled by /shipcover.
"""
from __future__ import annotations

import io
import secrets
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from .xp.card_assets_v6140 import circular_portrait
from .xp.visual_common import font, fit, gradient, jpeg_bytes

W, H = 1536, 768
BRAND_HANDLE = '@villeproxy'
_S = 3  # oversampling for smooth, continuous heart contour


def percentage():
    return secrets.randbelow(101)


def _cubic(p0, p1, p2, p3, steps=35):
    for i in range(steps + 1):
        t = i / steps
        u = 1 - t
        yield (
            u**3*p0[0] + 3*u*u*t*p1[0] + 3*u*t*t*p2[0] + t**3*p3[0],
            u**3*p0[1] + 3*u*u*t*p1[1] + 3*u*t*t*p2[1] + t**3*p3[1],
        )


def _heart_path():
    """Closed Bezier contour, replacing the circle + triangle junction."""
    curves = [
        ((768, 286), (808, 194), (890, 159), (956, 212)),
        ((956, 212), (1036, 280), (969, 386), (908, 455)),
        ((908, 455), (867, 502), (810, 552), (768, 587)),
        ((768, 587), (726, 552), (669, 502), (628, 455)),
        ((628, 455), (567, 386), (500, 280), (580, 212)),
        ((580, 212), (646, 159), (728, 194), (768, 286)),
    ]
    pts = []
    for seg in curves:
        pts.extend(_cubic(*seg))
    return pts


def _antialiased_heart():
    """A compact RGBA layer: mask and stroke downsampled with Lanczos."""
    # Work on a cropped region rather than oversampling the entire card (ARM friendly).
    x0, y0, x1, y1 = (468, 139, 1068, 623)
    sw, sh = (x1 - x0, y1 - y0)
    mask_hi = Image.new('L', (sw*_S, sh*_S), 0)
    d = ImageDraw.Draw(mask_hi)
    path = [((x-x0)*_S, (y-y0)*_S) for x,y in _heart_path()]
    d.polygon(path, fill=255)
    contour_hi = Image.new('L', mask_hi.size, 0)
    sd = ImageDraw.Draw(contour_hi)
    sd.line(path + [path[0]], fill=238, width=5*_S, joint='curve')

    mask = mask_hi.resize((sw,sh), Image.Resampling.LANCZOS)
    stroke = contour_hi.resize((sw,sh), Image.Resampling.LANCZOS)
    # Blur alpha only; heart shape remains crisp.
    shadow_mask = mask.filter(ImageFilter.GaussianBlur(22))
    shadow = Image.new('RGBA', (sw,sh), (70,15,40,0))
    shadow.putalpha(shadow_mask.point(lambda a: int(a*.54)))
    card = Image.new('RGBA', (sw,sh), (0,0,0,0))
    # Composite shifted shadow with clipping-safe paste into an independent layer.
    shifted_shadow = Image.new('RGBA', (sw, sh), (0,0,0,0))
    shifted_shadow.alpha_composite(shadow, (0, min(9, sh-1)))
    card = shifted_shadow

    # Vertical tint variation, restricted by the same continuous alpha mask.
    fill_img = Image.new('RGBA', (sw, sh), (0,0,0,0))
    fd = ImageDraw.Draw(fill_img)
    for yy in range(sh):
        t = yy / max(1, sh-1)
        # Smooth pink gradient, not segmented flat shapes.
        c = (int(255-28*t), int(111-38*t), int(174-29*t), 255)
        fd.line((0,yy,sw,yy), fill=c)
    fill_img.putalpha(mask)
    card = Image.alpha_composite(card, fill_img)

    # Soft upper sheen clipped to the same silhouette, no inner cutouts.
    sheen = Image.new('RGBA', (sw, sh), (0,0,0,0))
    sd2 = ImageDraw.Draw(sheen)
    sd2.ellipse((30,-200,sw-30,240), fill=(255,255,255,36))
    sheen_alpha = ImageChops.multiply(sheen.getchannel('A').filter(ImageFilter.GaussianBlur(34)), mask)
    sheen.putalpha(sheen_alpha)
    card = Image.alpha_composite(card, sheen)
    ring = Image.new('RGBA', (sw,sh), (255,203,224,0))
    ring.putalpha(stroke)
    card = Image.alpha_composite(card, ring)
    return card, (x0,y0)


def _top_icon(canvas: Image.Image, raw):
    if not raw:
        return
    try:
        with Image.open(io.BytesIO(raw)) as source:
            if source.width * source.height > 12_000_000:
                return
            logo = ImageOps.exif_transpose(source).convert('RGBA')
            logo.thumbnail((92,92), Image.Resampling.LANCZOS)
            halo = Image.new('RGBA', canvas.size, (0,0,0,0))
            ImageDraw.Draw(halo).ellipse((713,14,823,124), fill=(255,157,196,29))
            halo = halo.filter(ImageFilter.GaussianBlur(14))
            canvas.alpha_composite(halo)
            canvas.alpha_composite(logo,(768-logo.width//2,65-logo.height//2))
    except (OSError, ValueError, Image.DecompressionBombError):
        return


def render_ship(left, right, avatar_left=None, avatar_right=None, percent=None,
                bot_icon=None, brand_handle=BRAND_HANDLE):
    if percent is None:
        pct = percentage()
    elif isinstance(percent, bool):
        raise ValueError('invalid percentage')
    else:
        pct = int(percent)
        if not 0 <= pct <= 100:
            raise ValueError('percentage out of range')
    base = gradient((W,H), (49,6,22), (91,29,24)).convert('RGBA')
    ambiance = Image.new('RGBA', base.size, (0,0,0,0))
    d = ImageDraw.Draw(ambiance)
    d.ellipse((-160,-170,440,370), fill=(255,91,159,17))
    d.ellipse((1095,-115,1660,390), fill=(255,93,151,16))
    d.ellipse((1190,470,1660,920), fill=(255,169,105,14))
    d.ellipse((-185,460,260,900), fill=(134,57,92,13))
    base = Image.alpha_composite(base, ambiance)
    _top_icon(base, bot_icon)

    heart, origin = _antialiased_heart()
    base.alpha_composite(heart, origin)
    result = base.convert('RGB')
    d = ImageDraw.Draw(result)
    # Keep the original classic circular profile frame/positions.
    left_box = (72,175,350,453)
    right_box = (1186,175,1464,453)
    for box in (left_box, right_box):
        d.ellipse((box[0]-7,box[1]-7,box[2]+7,box[3]+7), outline=(255,138,183), width=6)
    circular_portrait(result, avatar_left, left_box, name=str(left).lstrip('@'))
    circular_portrait(result, avatar_right, right_box, name=str(right).lstrip('@'))
    d = ImageDraw.Draw(result)
    # Floating percentage: clean pill, low contrast border, no blocky geometry.
    d.rounded_rectangle((644,341,892,439), radius=37, fill=(235,123,175), outline=(255,195,220), width=2)
    d.text((768,389), f'{pct}%', anchor='mm', font=font(62,True), fill=(255,255,255))
    for label,center in ((left,211),(right,1325)):
        t, face = fit(d, str(label), 385, 46, 21, True)
        d.text((center,555),t,anchor='mm',font=face,fill=(250,245,250))
    brand = str(brand_handle or BRAND_HANDLE).strip() or BRAND_HANDLE
    label, face = fit(d, brand, 320, 34, 18, True)
    d.rounded_rectangle((574,639,962,716), radius=26, fill=(235,178,84))
    d.text((768,678),label,anchor='mm',font=face,fill=(21,18,20))
    return jpeg_bytes(result, quality=94)
