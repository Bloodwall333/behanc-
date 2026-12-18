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
        s = s[:maximum].rsplit(' ', 1)[0].rstrip() + '\n\nshort answer'
    return s


def cognitive_html(answer: str, *, fallback: bool=False) -> str:
    # MG106: display model content only; normalize Markdown tables and escape HTML.
    from .mg106_text import telegram_html
    return telegram_html(answer)


def panel_html(section: str='overview') -> str:
    content = {
        'overview': '<b>BEHANC</b>  <code>CONTROL CENTER</code>\n\n'
                    '<b>Media</b>     /play  /screen  /callhealth\n'
                    '<b>Intelligence</b>     @bot + question\n'
                    '<b>Social</b>     /quiz  /actv  /msg\n'
                    '<b>Groups</b>     /p  /panel\n\n'
                    '<i>short answers · runs on demand</i>',
        'media': '<b>BEHANC</b>  <code>MEDIA</code>\n\n'
                 '/play   music in the call\n'
                 '/screen   video in the call\n'
                 '/queue   queued tracks\n'
                 '/callhealth   engine status\n\n'
                 '<i>LIVE does not prove viewers get full FPS</i>',
        'cognitive': '<b>BEHANC</b>  <code>COGNITIVE</code>\n\n'
                     'mention the bot with your question\n\n'
                     '<code>@bot_username what is the difference between RAM and ROM?</code>\n\n'
                     'Sem respostas espontâneas. Sem histórico automático.',
        'social': '<b>BEHANC</b>  <code>SOCIAL</code>\n\n'
                  '/quiz   balanced questions\n'
                  '/quizmed   medium\n'
                  '/quizhard   hard\n'
                  '/actv   activity\n'
                  '/msg   messages today',
        'system': '<b>BEHANC</b>  <code>SYSTEM</code>\n\n'
                  '/behealth   core metrics\n'
                  '/panel   group admin\n'
                  '/p &lt;id&gt;   authorise a group in DM\n\n'
                  '<i>access follows your permissions</i>',
    }
    return content.get(section, content['overview'])


@lru_cache(maxsize=1)
def hub_image() -> bytes:
    """Cached hub banner for the bot-mention menu (bot.ui.renders.hub)."""
    from .ui.renders import hub
    return hub()
