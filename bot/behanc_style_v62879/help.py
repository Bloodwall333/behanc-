"""Restore Telegraph /help without re-registering handlers or touching other buttons."""
from __future__ import annotations
import html
import time
from telegram.error import RetryAfter
import logging
from pathlib import Path
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from .telegraph import publish, TelegraphUnavailable

log = logging.getLogger('behanc.help79')

CATEGORIES = (
    ('Grupo e administração', 'access modules admins adm audit warn unwarn warnings rights p rules note glock gunlock ginfo pin unpin antispam antibot log antidelete case'),
    ('Atividade e perfil', 'gc actv msg xp w d cw qw who rank ranking profile stats dcover v ivm levels level ship'),
    ('Voz, música e mídia', 'play screen music download queue nowplaying call callhealth upload delc trs trs_ocr vcover'),
    ('Jogos e comunidade', 'bet betstats chess brain quiz quizmed quizhard quizeasy quiztopics coin cf dare ship'),
    ('Conteúdo e automações', 'automation cyber news quotes quote philosophy fcover fportrait covers fig'),
    ('Sistema e ferramentas', 'help start ping status bot source incidents incident settings config search'),
)
CATS = [(name, set(words.split())) for name,words in CATEGORIES]


# BEHANC 6.28.83 | A 429 must never trigger another send/fallback in /help.
_help_retry_until = {}       # chat_id -> deadline; no global poisoning
_help_retry_last_log = {}    # chat_id -> last warning

def _retry_limited(exc, stage, chat_id):
    now = time.monotonic()
    key = str(chat_id)
    val = getattr(exc, 'retry_after', 1)
    try:
        seconds = float(val.total_seconds() if hasattr(val, 'total_seconds') else val)
    except (TypeError, ValueError, OverflowError):
        seconds = 60.0
    _help_retry_until[key] = max(_help_retry_until.get(key, 0.0), now + max(1.0, seconds) + .2)
    if now - _help_retry_last_log.get(key, 0.0) >= 60 or key not in _help_retry_last_log:
        log.warning('help83: rate limited at %s; paused until permitted (%.0fs)', stage, seconds)
        _help_retry_last_log[key] = now
    # Protect bounded memory in large deployments; never remove active pauses.
    if len(_help_retry_until) > 512:
        for old_key, deadline in tuple(_help_retry_until.items()):
            if deadline < now:
                _help_retry_until.pop(old_key, None)
                _help_retry_last_log.pop(old_key, None)

def categorized(names, descriptions):
    sections = [(title, []) for title, _ in CATS]
    sections.append(('Outros comandos', []))
    for command in sorted(set(names)):
        if not (isinstance(command, str) and command.isascii() and command.replace('_','').isalnum() and len(command) < 33):
            continue
        desc = str(descriptions.get(command, 'Função disponível no BEHANC')).strip()
        desc = desc.replace('\n', ' ')
        for i, (_, values) in enumerate(CATS):
            if command in values:
                sections[i][1].append((command, desc))
                break
        else:
            sections[-1][1].append((command,desc))
    return [(title, sorted(items)) for title, items in sections if items]

def eligible(names, owner_set, admin_set, is_owner, is_admin, hidden):
    # Reuse exactly the permission/hidden rule of the original 6.28.62 help.
    return [n for n in names if is_owner or (n not in owner_set and (is_admin or n not in admin_set) and not hidden(n))]

async def render_help(commands, update, args):
    """Return True only after sending Telegraph link. False preserves old fallback."""
    chat = update.effective_chat
    if chat and time.monotonic() < _help_retry_until.get(str(chat.id), 0.0):
        return True  # Handled: do not invoke the legacy help fallback.
    from bot.behanc_v62862.capabilities import OWNER, ADMIN, registered, is_admin
    from bot.behanc_v62862.commands import DESCRIPTIONS
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return False
    is_owner = bool(user.id == commands.r.owner and chat.type == 'private')
    admin = False
    if chat.type in ('group', 'supergroup'):
        try:
            admin = is_admin(await commands.r.bot.get_chat_member(chat.id, user.id, read_timeout=5))
        except RetryAfter as exc:
            _retry_limited(exc, 'admin_check', chat.id)
            return True  # Do not call sendMessage or legacy fallback during 429.
        except Exception as exc:
            log.warning('help79: administrator check unavailable: %s', type(exc).__name__)
    names = eligible(sorted(registered(commands.r.app)), OWNER, ADMIN, is_owner, admin, commands.r.hidden)
    descriptions = {}
    for name in names:
        try:
            descriptions[name] = DESCRIPTIONS.get(name) or commands.r.description(name)
        except Exception:
            descriptions[name] = 'Comando registrado'
    sections = categorized(names, descriptions)
    if not sections:
        return False
    role = 'owner' if is_owner else ('admin' if admin else 'public')
    try:
        url = await publish(Path(__file__).resolve().parents[2], sections, role)
    except (TelegraphUnavailable, TimeoutError, OSError, ValueError) as exc:
        log.warning('help79: publishing unavailable: %s; legacy help retained', type(exc).__name__)
        return False
    except Exception as exc:
        log.exception('help79: unexpected error; legacy help retained')
        return False
    count = sum(len(items) for _, items in sections)
    # BEHANC_STYLE80_62880 | Clean editorial response; preserve the original button.
    message = ('<b>Behanc</b>\n'
               '<a href="' + html.escape(url, quote=True) + '">Biblioteca de funções</a>\n'
               f'{count} comandos disponíveis. Organizados por finalidade.')
    markup = InlineKeyboardMarkup([[InlineKeyboardButton('Abrir catálogo', url=url)]])
    try:
        await update.effective_message.reply_text(message, parse_mode='HTML', reply_markup=markup,
            link_preview_options=LinkPreviewOptions(is_disabled=False, url=url), do_quote=False)
        return True
    except RetryAfter as exc:
        _retry_limited(exc, 'rich_send', chat.id)
        return True  # Never retry an API send after RetryAfter.
    except Exception as exc:
        # Preview reattempt is allowed only for a rejected link format.
        from telegram.error import BadRequest
        if not isinstance(exc, BadRequest):
            log.warning('help83: link failed without retry: %s', type(exc).__name__)
            return True  # Delivery state may be uncertain; avoid duplicates.
        log.warning('help79: rich link failed: %s', type(exc).__name__)
        try:
            await update.effective_message.reply_text(message, parse_mode='HTML', reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True), do_quote=False)
            return True
        except RetryAfter as second:
            _retry_limited(second, 'simple_send', chat.id)
            return True
        except Exception as second:
            log.warning('help79: send failed: %s', type(second).__name__)
            return True  # Avoid triggering the legacy fallback again.
