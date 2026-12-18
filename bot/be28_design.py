"""Hub panel text helpers + the cached hub banner (drawn by bot.ui.renders)."""
from __future__ import annotations
from functools import lru_cache
from html import escape
import re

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
    """Cached hub banner for the bot-mention menu (bot.ui.renders.hub)."""
    from .ui.renders import hub
    return hub()
