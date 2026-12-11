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
        s = s[:maximum].rsplit(' ', 1)[0].rstrip() + '\n\nResposta resumida.'
    return s


def cognitive_html(answer: str, *, fallback: bool=False) -> str:
    # MG106: display model content only; normalize Markdown tables and escape HTML.
    from .mg106_text import telegram_html
    return telegram_html(answer)


def panel_html(section: str='overview') -> str:
    content = {
        'overview': '<b>BEHANC</b>  <code>CONTROL CENTER</code>\n\n'
                    '<b>Media</b>     /play  /screen  /callhealth\n'
                    '<b>Intelligence</b>     @bot + pergunta\n'
                    '<b>Social</b>     /quiz  /actv  /msg\n'
                    '<b>Groups</b>     /p  /panel\n\n'
                    '<i>Interfaces concisas. Processamento sob demanda.</i>',
        'media': '<b>BEHANC</b>  <code>MEDIA</code>\n\n'
                 '/play   Música na chamada\n'
                 '/screen   Vídeo em chamada\n'
                 '/queue   Faixas pendentes\n'
                 '/callhealth   Estado do motor\n\n'
                 '<i>O status LIVE não comprova FPS recebido.</i>',
        'cognitive': '<b>BEHANC</b>  <code>COGNITIVE</code>\n\n'
                     'Marque o bot e faça sua pergunta.\n\n'
                     '<code>@username_do_bot Qual a diferença entre RAM e ROM?</code>\n\n'
                     'Sem respostas espontâneas. Sem histórico automático.',
        'social': '<b>BEHANC</b>  <code>SOCIAL</code>\n\n'
                  '/quiz   Perguntas balanceadas\n'
                  '/quizmed   Nível intermediário\n'
                  '/quizhard   Nível avançado\n'
                  '/actv   Atividade\n'
                  '/msg   Mensagens do dia',
        'system': '<b>BEHANC</b>  <code>SYSTEM</code>\n\n'
                  '/behealth   Métricas do núcleo\n'
                  '/panel   Administração do grupo\n'
                  '/p &lt;id&gt;   Autorizar grupo na DM\n\n'
                  '<i>O acesso é verificado pelos controles existentes.</i>',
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
