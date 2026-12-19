"""BEHANC iOS-black design primitives. Bot API text supports HTML, not CSS/glass."""
from __future__ import annotations
from functools import lru_cache
from html import escape
import io
import re
from PIL import Image, ImageDraw, ImageFont, ImageFilter

FONT_PATHS = (
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf',
    '/system/fonts/Roboto-Regular.ttf',
)


def font(size: int):
    for path in FONT_PATHS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def safe_text(s: str, maximum: int = 3200) -> str:
    """Strip control chars and bound Telegram-visible model output safely."""
    s = str(s or '').replace('\r\n', '\n').replace('\r', '\n')
    s = ''.join(ch for ch in s if ch in '\n\t' or (ord(ch) >= 32 and ord(ch) != 127))
    s = re.sub(r'\n{4,}', '\n\n\n', s).strip()
    if len(s) > maximum:
        s = s[:maximum].rsplit(' ', 1)[0].rstrip() + '\n<i>trimmed.</i>'
    return s


def cognitive_html(answer: str, *, fallback: bool=False) -> str:
    # MG106: display model content only; normalize Markdown tables and escape HTML.
    from .mg106_text import telegram_html
    return telegram_html(answer)


def panel_html(section: str='overview') -> str:
    content = {
        'overview': '<b>behanc</b>  <code>control center</code>\n'
                    'media  /play  /screen  /callhealth\n'
                    'mind  @bot + your question\n'
                    'social  /quiz  /actv  /msg\n'
                    'groups  /p  /panel\n'
                    '<i>quiet until called.</i>',
        'media': '<b>behanc</b>  <code>media</code>\n'
                 '/play  music in the call\n'
                 '/screen  video in the call\n'
                 '/queue  what plays next\n'
                 '/callhealth  engine state\n'
                 '<i>live means sending, not that anyone receives every frame.</i>',
        'cognitive': '<b>behanc</b>  <code>mind</code>\n'
                     'tag the bot and ask.\n'
                     '<code>@bot what is the difference between ram and rom?</code>\n'
                     '<i>no unprompted replies. no stored history.</i>',
        'social': '<b>behanc</b>  <code>social</code>\n'
                  '/quiz  balanced questions\n'
                  '/quizmed  a little harder\n'
                  '/quizhard  no mercy\n'
                  '/actv  who is around\n'
                  '/msg  today in messages',
        'system': '<b>behanc</b>  <code>system</code>\n'
                  '/behealth  core metrics\n'
                  '/panel  group settings\n'
                  '/p &lt;id&gt;  authorize a group, in dm\n'
                  '<i>access is checked every time.</i>',
    }
    return content.get(section, content['overview'])


@lru_cache(maxsize=1)
def hub_image() -> bytes:
    """Lightweight cached black/gunmetal JPEG for the new BEHANC hub only."""
    w, h = 1120, 500
    img=Image.new('RGB',(w,h),(7,8,11))
    glow=Image.new('RGBA',(w,h),(0,0,0,0))
    gd=ImageDraw.Draw(glow)
    gd.ellipse((180,-240,960,510),fill=(115,126,147,42))
    gd.ellipse((690,30,1240,490),fill=(100,112,128,24))
    glow=glow.filter(ImageFilter.GaussianBlur(85))
    img=Image.alpha_composite(img.convert('RGBA'),glow)
    panel=Image.new('RGBA',(w,h),(0,0,0,0)); p=ImageDraw.Draw(panel)
    p.rounded_rectangle((52,48,1067,453),radius=42,fill=(18,20,25,198),outline=(128,134,149,88),width=2)
    p.line((100,124,1020,124),fill=(184,191,203,45),width=2)
    p.text((102,151),'BEHANC',font=font(88),fill=(250,251,255,255))
    p.text((105,283),'COGNITIVE  /  MEDIA  /  COMMUNITY',font=font(29),fill=(179,188,202,255))
    p.text((105,351),'DESIGNED FOR TELEGRAM',font=font(21),fill=(118,129,147,255))
    out=Image.alpha_composite(img,panel).convert('RGB')
    b=io.BytesIO(); out.save(b,format='JPEG',quality=87,optimize=True)
    return b.getvalue()
