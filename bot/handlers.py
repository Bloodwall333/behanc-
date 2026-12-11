"""Role-based Telegram commands, native dashboards and welcome presentation."""
import functools
import asyncio
import random
import shutil
import time
import re
import logging
from telegram import (BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats,
    BotCommandScopeChat, BotCommandScopeAllChatAdministrators, BotCommandScopeDefault,
    ChatAdministratorRights, InlineKeyboardButton as TelegramButton, InlineKeyboardMarkup as Markup,
    KeyboardButton, KeyboardButtonRequestChat, ReplyKeyboardMarkup, ReplyKeyboardRemove,
    MenuButtonCommands)
from telegram.error import BadRequest, TelegramError
from telegram.ext import CommandHandler, CallbackQueryHandler, ChatMemberHandler, MessageHandler, filters
from .config import LABELS, MEDIA, parse_duration
from .service import escaped
from .content_config import KINDS, DIFFICULTIES, Interval, parse_interval
from .web import SourceUnavailable
from .link_media import LinkMediaError, ProgressNotice, safe_link, human_size
import tempfile
from pathlib import Path
from contextlib import ExitStack
from telegram import InputMediaPhoto, InputMediaVideo
from .link_media import MediaBatch
from .screen_media import parse_timestamp, photo_duration
from .private_upload import UploadInbox, validate_mp4_info
from .mtproto_upload import upload_limit_bytes, download_private_mp4


def _button_caption(raw):
    """Improve action-label typography without modifying user names or URLs."""
    value = str(raw)
    if not value.strip():return value
    if value.startswith(('[', '@', '#')):return value
    if value.isupper() and sum(ch.isalpha() for ch in value) >= 3:
        return value[:1].upper() + value[1:].lower()
    return value[:1].upper() + value[1:]


def Button(text, **kwargs):
    """Prefer blue action buttons and green positive actions where supported.

    Older clients may render all buttons with their own theme; this does not
    change callback payloads or rely on CSS inside Telegram.
    """
    label = _button_caption(text)
    key = label.casefold()
    style = ('danger' if any(t in key for t in ('remover', 'desativar', 'stop', 'cancelar', 'disable'))
             else 'success' if any(t in key for t in ('ativar', 'salvar', 'confirmar', 'play', 'add to a group'))
             else 'primary')
    try:
        return TelegramButton(label, style=style, **kwargs)
    except TypeError:
        return TelegramButton(label, **kwargs)


async def safe_reply(message, text, **kwargs):
    """Send command feedback without a dangling reply reference.

    A group auto-deletion bot may remove the user's command immediately.
    Telegram then rejects a quoted reply with 'Message to be replied not found'.
    """
    try:
        return await message.reply_text(text, do_quote=False, **kwargs)
    except BadRequest as exc:
        if 'can\'t parse entities' in str(exc).lower() or 'unclosed start tag' in str(exc).lower():
            # Telegram rejected this send. Retry as unformatted text, once.
            kwargs['parse_mode'] = None
            kwargs.pop('entities', None)
            from html import unescape as _html_unescape
            import re as _html_re
            plain = _html_unescape(_html_re.sub(r'</?(?:b|i|u|s|code|pre|a)(?:\s+[^>]*)?>', '', text, flags=_html_re.I))
            return await message.reply_text(plain, do_quote=False, **kwargs)
        if 'message to be replied not found' not in str(exc).lower():
            raise
        kwargs.pop('do_quote', None)
        thread = getattr(message, 'message_thread_id', None)
        if thread is not None:
            kwargs.setdefault('message_thread_id', thread)
        return await message.get_bot().send_message(chat_id=message.chat_id, text=text, **kwargs)

# All commands are English. Group status and deletion reports remain in Arabic.
OWNER_ID = int(__import__('os').getenv('OWNER_ID', '0') or 0)  # set in .env

COMMON = [
    ("start", "Open the welcome screen"),
    ("bot", "Open the welcome screen"),
    ("help", "Show available commands and their purpose"),
    ("id", "Display your Telegram ID and chat ID"),
    ("ttt", "Start a two-player tic-tac-toe game"),
    ("quiz", "Play reasoning quizzes or /quiz write"),
    ("quizeasy", "Play an easy quiz"),
    ("quizmed", "Play a medium quiz with exam visuals"),
    ("quizhard", "Play a challenging quiz with exam visuals"),
    ("cf", "Flip a fair coin with animated stickers"),
    ("coin", "Animated coin flip (alias /cf)"),
    ("play", "Queue a YouTube or SoundCloud track in voice call"),
    ("music", "Send MP3 music with a large album cover"),
    ("queue", "View the current music queue"),
    ("nowplaying", "Show current voice music"),
    ("screen", "Broadcast video, a direct photo or an MP4 upload"),
    ("party", "Party challenges, choices, moods and vote-to-skip"),
    ("callhealth", "See current call owner and worker health"),
    ("cw", "Show persistent voice-call ranking card"),
    ("qw", "Show persistent quiz ranking card"),
    ("ship", "Generate a premium compatibility card for two known members"),
    ("v", "Show your or a member’s profile photo"),
]
ADMIN = [
    ("panel", "Open the group settings dashboard"),
    ("groups", "Choose a group from private chat"),
    ("delc", "Set media deletion timer or disable it"),
    ("types", "Choose media types to delete"),
    ("antidelete", "Protect a user ID from media deletion in this group"),
    ("news", "Set news and media publication intervals"),
    ("f", "Schedule premium verified quote cards"),
    ("shitpost", "Schedule relevant memes and short videos"),
    ("facts", "Schedule sourced encyclopedic curiosities"),
    ("debate", "Schedule topics for group discussion"),
    ("automation", "View or stop all publication schedules"),
    ("games", "Enable or disable group games"),
    ("reports", "Enable or disable Arabic deletion reports"),
    ("errors", "Review group errors or mark them resolved"),
    ("report", "View deletion and queue statistics"),
    ("videonews", "Publish short technology and news videos"),
    ("headlines", "Publish sourced world headlines"),
    ("cyber", "Publish cybersecurity news briefs"),
    ("science", "Publish science news briefs"),
    ("history", "Publish Wikimedia historical events"),
    ("brain", "Publish difficult trivia challenges"),
    ("call", "Control an optional group voice companion"),
    ("download", "Download public video or image URL to the group"),
    ("pause", "Pause call music playback"),
    ("resume", "Resume call music playback"),
    ("skip", "Skip current voice music"),
    ("stop", "Stop music and clear the queue"),
    ("volume", "Set call volume from 1 to 200"),
    ("playtime", "Set maximum playback time per track"),
]
MEMBER_HELP = """<b>MEDIA GUARD | COMMAND DIRECTORY</b>

<b>GENERAL</b>
/start : Open the welcome screen.
/help : Show the commands available to you.
/id : Show your user ID and current chat ID.

<b>MUSIC | CONFIGURED VOICE GROUP</b>
/play song name or HTTPS link : Add a track to the group voice call.
/music song name or HTTPS link : Send the large cover and an MP3 audio player.
/download HTTPS link : Download a public video or image with status and progress.
/queue : List queued tracks.
/nowplaying : Show the track currently playing.
/party pulse | challenge | pick A | B | mood cinematic | vote : Interactive group-call party.
/callhealth : Inspect call ownership and voice worker status.

<b>SCREEN | GROUP MEMBERS</b>
/screen HTTPS_URL : Broadcast videos from public pages or one direct image link.
/screen fast HTTPS_URL : Try progressive playback (may use 360p).
/screen photo HTTPS_URL 45 : Display only that direct photo for 45 seconds (5-300).
/screen upload : Open a secure DM to upload one MP4 (up to 600 MiB).
/screen status | panel : View playback and open the button controls.
/screen forward 10 | back 10 : Move ahead or backward 10 seconds.
/screen seek 01:30 : Move to an absolute playback position.
/screen next : Play the next playlist item.
/screen pause | resume | stop : Manage the current broadcast.
/screen optimize auto|quality|balanced|stable : Choose next-broadcast quality.
All group members can use these commands in the configured voice group.

Audio sources: YouTube and SoundCloud (no paid API). Public availability and rights vary.

<b>GROUP GAMES</b>
/ttt : Start a two-player tic-tac-toe match.
/quiz [easy|medium|hard|random] : Play a reviewed progressive cognitive quiz in Portuguese.
/quiz write : Written reasoning with correct/incorrect scoring.
/write your reasoning : Submit a justification to the active write quiz.
/cf : Flip a coin; results are video stickers.
/coin : Alias for /cf.

Group games are available only when enabled by a group administrator."""
ADMIN_HELP = """<b>ADMINISTRATOR COMMANDS</b>

/panel : Configure linked groups and select the target for private commands.
/groups : Select and verify a group in the bot's private chat.
/delc 7m : Enable automatic media deletion after seven minutes.
/delc off : Disable deletion and cancel pending media jobs.
/delc status : Print the current deletion status in Arabic.
/types photo video sticker animation : Set monitored media categories.
/antidelete 123456789 on : Protect this user's media in the selected group.
/antidelete 123456789 off : Remove protection for future messages.
/antidelete list : List protected user IDs.
/news 5m or /news 5m-10m : Portuguese news with an MP4 and direct article link.
/news on | off | now | status : Manage the news module.
/quiz 10m random : Schedule internet quizzes. No questions are stored in the code.
/quiz off | status : Control the quiz schedule.
/f 1h : Schedule verified philosophical images.
/shitpost 15m : Schedule relevant memes and short videos.
/facts 15m : Schedule sourced curiosities.
/debate 30m : Schedule online themes for discussion.
/videonews 30m | now | off : Independent short news and technology videos.
/headlines 15m | now | off : Latest world headlines, without required video.
/cyber 20m | now | off : Cybersecurity headlines from named publishers.
/science 25m | now | off : Science and research headlines.
/history 1h | now | off : Today in history (Wikimedia).
/brain 20m | now | off : Difficult group trivia quiz.
/call join | auto | leave | status : MTProto voice companion. Requires external account session.
/screen HTTPS link : Broadcast public videos from galleries and direct image URLs.
/screencover HTTPS_IMAGE_URL | status | off : Set the call monitor photo and Telegraph link.
/screen upload : Receive one MP4 securely in DM to stream in the voice group.
/download HTTPS link : Send both photos and videos from a mixed public gallery.
/screen panel : Open shared member playback controls (also available to admins).
/screen photo HTTPS_URL 45 : Show still image for 45 seconds.
/screen forward|back 10 | seek 01:30 | next | pause | resume | stop : Group playback controls.
/screen optimize auto|quality|balanced|stable : Set the next broadcast profile.
/pause | /resume : Pause or resume the current music in call.
/skip : Play the next queued track.
/stop : Stop music and clear the queue without leaving the call.
/volume 70 : Set call volume (1-200).
/playtime 30m : Limit how long each track plays; /playtime off uses full duration.
/party pulse | challenge | pick A | B | mood cinematic | vote : Group-call entertainment.
/callhealth : Call ownership, restart budget and worker status.
/automation status | off : Inspect or stop publication schedules.

All publication modules accept on, off, now, status, a fixed interval (30s, 5m) or a random range (5m-10m). Minimum: 10 seconds. Use a command in a forum topic to select that destination.
/games on | off | status : Control group games.
/reports on | off | status : Control Arabic deletion reports.
/errors : List unresolved group errors.
/errors clear : Mark open group errors as resolved.
/report : View media deletion statistics and pending tasks.

Group administration commands require actual Telegram group administrator status. In private chat, select a group through /panel first. No fixed administrator ID is required."""



# Native command descriptions use English, except Arabic moderation output.
ADMIN.append(('tcover', 'Set the command directory Telegraph cover'))
OWNER_ONLY = [('screencover', 'Configure the /screen photo and Telegraph report'), ('tcover', 'Set the command directory Telegraph cover'), ('shipcover', 'Set the ship-result bot icon'), ('visualcover', 'Set XP, level, ranking, philosophy or admin cover'), ('wcover', 'Set the ranking header cover'), ('xpcover', 'Set the XP Telegraph cover'), ('dcover', 'Set the global logo on generated bot images'), ('fcover', 'Definir o banner superior da filosofia'), ('fportrait', 'Definir o retrato da filosofia')]


def protected(function):
    @functools.wraps(function)
    async def wrapper(self, update, context):
        user, chat = update.effective_user, update.effective_chat
        if user and not self.s.gate.allow(("incoming", user.id), 12, 10):
            if update.callback_query:
                await update.callback_query.answer("Too many requests. Please try again shortly.")
            return
        started_at = time.perf_counter()
        try:
            return await function(self, update, context)
        except (ValueError, PermissionError) as exc:
            if isinstance(exc, PermissionError):
                logging.getLogger('media_guard.permissions').info('Rejected settings change: not an admin')
            if update.callback_query:
                await update.callback_query.answer(str(exc)[:180], show_alert=True)
            elif update.effective_message:
                await safe_reply(update.effective_message, str(exc))
        except SourceUnavailable as exc:  # MG_SOURCE_LIMIT_62720
            oversized = 'configured transfer limit' in str(exc).casefold()
            ref = await self.s.errors.record(
                'source_size_limit' if oversized else 'source_unavailable',
                exc, chat.id if chat else None)
            message = ('A fonte ultrapassou o limite seguro de transferência. '
                       'Tente outra origem ou consulte /errors. '
                       if oversized else
                       'A fonte externa está indisponível. Consulte /errors. ')
            try:
                if update.callback_query:
                    await update.callback_query.answer((message + f'Ref: {ref}')[:180], show_alert=True)
                elif update.effective_message:
                    await safe_reply(update.effective_message, message + f'Ref: {ref}')
            except TelegramError:
                pass
        except Exception as exc:
            ref = await self.s.errors.record("handler_failure", exc, chat.id if chat else None)
            try:
                if update.callback_query:
                    await update.callback_query.answer(f"Request failed. Reference: {ref}", show_alert=True)
                elif update.effective_message:
                    await safe_reply(update.effective_message, f"Request failed. Reference: {ref}")
            except TelegramError:
                pass
        finally:
            from .perf_guard_v62720 import record_handler_latency
            record_handler_latency(time.perf_counter() - started_at, function.__name__)
    return wrapper

class Handlers:
    def __init__(self, service):
        self.s = service
        from .mega_browser import MegaBrowser
        self.mega_browser = MegaBrowser()
        self.upload_inbox = UploadInbox()
        self.upload_selection = {}
        self.upload_in_flight = set()

    @staticmethod
    def _mega_keyboard(rows):
        """Render only valid pairs, without assuming every plugin row is a 2-tuple."""
        result = []
        for row in rows or []:
            if not isinstance(row, (tuple, list)):
                continue
            buttons = []
            for item in row:
                if not isinstance(item, (tuple, list)) or len(item) < 2:
                    continue
                label, data = item[0], item[1]
                if not isinstance(data, str) or not data.startswith('mb:') or len(data) > 64:
                    continue
                buttons.append(Button(str(label)[:64], callback_data=data))
            if buttons:
                result.append(buttons)
        if not result:
            raise ValueError('MEGA folder has no valid navigation controls.')
        return Markup(result)

    @property
    def add_url(self):
        return f"https://t.me/{self.s.bot.username}?startgroup=setup&admin=delete_messages+pin_messages"

    def home_buttons(self, admin=False):
        rows = [[Button('Add To A Group', url=self.add_url)]]
        if admin:
            rows += [[Button('My Groups', callback_data='home:groups')]]
        rows += [[Button('Commands', callback_data='home:help')],
                 [Button('Information', callback_data='home:info')]]
        return Markup(rows)

    async def refresh_private_commands(self, user_id):
        """Per-DM command menus expose admin functions only to verified group admins."""
        groups = await self.s.user_groups(user_id)
        # MG_FINAL_CORE_62775: unified scope, no admin settings in member DM
        if getattr(self.s, "final_core", None) is not None:
            try:
                await self.s.final_core.menus.refresh_private(user_id, bool(groups))
            except Exception as exc:
                await self.s.errors.record("personal_command_scope", exc)
            return bool(groups)
        if user_id == OWNER_ID:
            commands = COMMON + ADMIN + OWNER_ONLY
        elif groups:
            commands = COMMON + ADMIN
        else:
            commands = COMMON
        try:
            await self.s.bot.set_my_commands([BotCommand(n, d) for n, d in commands], scope=BotCommandScopeChat(chat_id=user_id))
        except TelegramError as exc:
            await self.s.errors.record("personal_command_scope", exc)
        return bool(groups)

    async def is_admin(self, update):
        user, chat = update.effective_user, update.effective_chat
        if not user or not chat or (update.effective_message and update.effective_message.sender_chat):
            return False
        if chat.type == "private":
            return bool(await self.s.user_groups(user.id))
        if chat.type in ("group", "supergroup"):
            try:
                await self.s.require_admin(user.id, chat.id)
                return True
            except (ValueError, PermissionError):
                pass
        return False

    def panel(self, cfg, section='general'):
        cid, version = cfg['chat_id'], cfg['version']
        def action(label, key, value):
            return Button(label, callback_data=f'c:{cid}:{version}:{key}:{value}')
        select = {
            'general':'General','content':'Content','media':'Media',
            'appearance':'Appearance','system':'System'
        }
        if section not in select:section='general'
        text = (f'<b>Group Settings · {select[section]}</b>\n'
                f'{escaped(cfg["title"])}\n'
                f'Status: {"Active" if cfg["enabled"] else "Inactive"} · '
                f'Deletion: {cfg["delay_seconds"]}s')
        rows = []
        if section=='general':
            rows.append([action('Disable Deletion' if cfg['enabled'] else 'Enable Deletion',
                                'enabled',int(not cfg['enabled']))])
            rows.append([action(f'{minutes}m','delay_seconds',minutes*60) for minutes in (1,3,6,7)])
            rows.append([action(f'{minutes}m','delay_seconds',minutes*60) for minutes in (10,15,30,60)])
            text += f'\nMedia types: {len(cfg["media"])}/{len(MEDIA)}'
            for i in range(0,len(MEDIA),2):
                rows.append([action(f'{"✓ " if m in cfg["media"] else ""}{LABELS[m]}','media',m)
                             for m in MEDIA[i:i+2]])
        elif section=='content':
            for key,name in [('news_enabled','News'),('games_enabled','Games'),('reports','Reports')]:
                rows.append([action(f'{name}: {"On" if cfg[key] else "Off"}',key,int(not cfg[key]))])
        elif section=='media':
            rows.append([Button('Screen Controls',callback_data=f'sc:show:{cid}')])
            text += '\nUse /play, /screen and /call for media and voice.'
        elif section=='appearance':
            text += ('\nSet an HTTPS visual cover in the group with\n'
                     '/visualcover xp|level|ranking|philosophy|admin URL')
        elif section=='system':
            text += '\nUse /callhealth and /errors for service diagnostics.'
        for row in (('general','content','media'),('appearance','system')):
            rows.append([Button(select[label],callback_data=f'v:{cid}:{label}') for label in row])
        rows.append([Button('Refresh',callback_data=f'v:{cid}:{section}'),
                     Button('Back To Groups',callback_data='home:groups')])
        return text,Markup(rows)

    async def choose(self, message):
        rights = ChatAdministratorRights(is_anonymous=False, can_manage_chat=True, can_delete_messages=False,
            can_manage_video_chats=False, can_restrict_members=False, can_promote_members=False,
            can_change_info=False, can_invite_users=False, can_post_stories=False, can_edit_stories=False, can_delete_stories=False)
        request = KeyboardButtonRequestChat(request_id=812, chat_is_channel=False,
            user_administrator_rights=rights, bot_is_member=True, request_title=True)
        keyboard = ReplyKeyboardMarkup([[KeyboardButton("Select Group", request_chat=request)], ["/panel"]], resize_keyboard=True, one_time_keyboard=True)
        await safe_reply(message, "Select a group where you and this bot have administrator permissions.", reply_markup=keyboard)

    async def show_groups(self, message, user_id, edit=False):
        groups = await self.s.user_groups(user_id)
        text = "<b>Manage Groups</b>\n\nSelect a group to configure."
        if not groups:
            text += "\n\nNo verified groups. Add this bot or use /panel in a group."
        rows = [[Button(g["title"][:45] or str(g["chat_id"]), callback_data=f"p:{g['chat_id']}")] for g in groups]
        rows += [[Button("ADD BOT", url=self.add_url), Button("SELECT GROUP", callback_data="home:choose")]]
        if edit and not message.photo:
            try:
                return await message.edit_text(text, parse_mode="HTML", reply_markup=Markup(rows))
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    return
                raise
        return await safe_reply(message, text, parse_mode="HTML", reply_markup=Markup(rows))

    async def admin_group(self, update):
        if (not update.effective_user or not update.effective_chat or
            update.effective_chat.type not in ("private", "group", "supergroup") or update.effective_message.sender_chat):
            raise ValueError("Run this command from your private chat or as a group administrator.")
        if update.effective_chat.type == "private":
            chat_id = await self.s.db.selected_group(update.effective_user.id)
            if chat_id is None:
                raise ValueError("Select an administrator-managed group using /panel first.")
            await self.s.register(update.effective_user.id, chat_id)
            return chat_id
        await self.s.register(update.effective_user.id, update.effective_chat.id)
        await self.s.db.select_group(update.effective_user.id, update.effective_chat.id)
        return update.effective_chat.id

    @protected
    async def start(self, update, context):
        chat = update.effective_chat
        if chat.type != "private":
            if context.args and context.args[0] == "setup":
                return await self.panel_command(update, context)
            return await safe_reply(update.effective_message, 'Open /help for commands.')
        if context.args and context.args[0].startswith('upload_'):
            token = context.args[0][7:]
            grant = self.upload_inbox.get(token, update.effective_user.id)
            if not grant:
                raise ValueError('This upload request is invalid, expired or belongs to another member.')
            self.upload_selection[update.effective_user.id] = token
            return await safe_reply(update.effective_message,
                'Screen · envio privado\nEnvie um MP4 como vídeo ou documento. '
                f'Limite: {upload_limit_bytes() // (1024*1024)} MiB via MTProto. '
                'The file will be validated and played in your group call, then deleted. '
                'This request expires in 15 minutes.')
        is_admin = await self.refresh_private_commands(update.effective_user.id)
        await safe_reply(update.effective_message, 'Open /help for commands.', reply_markup=self.home_buttons(is_admin))
        if context.args and re.fullmatch(r"p_-\d+", context.args[0]):
            cid = int(context.args[0][2:])
            cfg = await self.s.register(update.effective_user.id, cid)
            await self.s.db.select_group(update.effective_user.id, cid)
            await self.refresh_private_commands(update.effective_user.id)
            content, markup = await self.content_panel(cfg)
            await safe_reply(update.effective_message, content, parse_mode="HTML", reply_markup=markup)

    def _help_keyboard(self, index, total):
        nav = []
        if index > 0:
            nav.append(Button('PREVIOUS', callback_data=f'mghelp:{index-1}'))
        nav.append(Button(f'{index+1} / {total}', callback_data=f'mghelp:{index}'))
        if index + 1 < total:
            nav.append(Button('NEXT', callback_data=f'mghelp:{index+1}'))
        rows = [nav]
        rows.append([Button('START', callback_data='mghelp:0')])
        return Markup(rows)

    async def _send_command_directory(self, message, app, index=0, *, edit=False):
        from .command_directory import build_pages
        pages = build_pages(app)
        index = max(0, min(int(index), len(pages) - 1))
        markup = self._help_keyboard(index, len(pages))
        if edit:
            try:
                return await message.edit_text(pages[index], parse_mode='HTML', reply_markup=markup)
            except BadRequest as exc:
                if 'not modified' in str(exc).lower():
                    return None
                if 'message to edit not found' not in str(exc).lower():
                    raise
        return await safe_reply(message, pages[index], parse_mode='HTML', reply_markup=markup)

    def _help_publisher(self):
        if not hasattr(self, '_help_pub_v6113'):
            from .help_telegraph_v6113 import HelpTelegraph
            self._help_pub_v6113 = HelpTelegraph(self.s)
        return self._help_pub_v6113

    @protected
    async def help_command(self, update, context):
        try:
            return await self._help_publisher().send_link(
                update.effective_message, context.application, update.effective_chat.id)
        except Exception as exc:
            logging.getLogger('media_guard.help').warning('Telegraph help unavailable: %s',type(exc).__name__)
            return await safe_reply(update.effective_message,
                'O guia de comandos está temporariamente indisponível. Tente novamente mais tarde.')

    @protected
    async def tcover_command(self, update, context):
        try:
            user,chat=update.effective_user,update.effective_chat
            owner = bool(user and user.id == OWNER_ID)
            if not owner and not await self.is_admin(update):
                raise PermissionError('Somente administradores podem alterar a capa.')
            scope=chat.id if chat.type in ('group','supergroup') else 0
            helper=self._help_publisher()
            arg=(context.args or ['status'])[0]
            if len(context.args or []) > 1:
                raise ValueError('Use /tcover URL | remover | status.')
            if arg.casefold() in ('status','show'):
                configured=bool(helper.cover(scope))
                return await safe_reply(update.effective_message,
                    'Capa de comandos: configurada.' if configured else 'Capa de comandos: não configurada.')
            if arg.casefold() in ('remove','off','clear','remover'):
                await helper.change_cover(scope,'remove')
                return await safe_reply(update.effective_message,'Capa de comandos removida.')
            await helper.change_cover(scope,arg)
            return await safe_reply(update.effective_message,
                'Capa salva. A página será atualizada na próxima consulta, respeitando os limites do Telegraph.')
        except (ValueError,PermissionError) as exc:
            return await safe_reply(update.effective_message,str(exc))

    @protected
    async def help_callback(self, update, context):
        query=update.callback_query
        if not query:return
        await query.answer()
        try:
            await self._help_publisher().send_link(query.message,context.application,query.message.chat.id)
        except Exception:
            await query.answer('Página indisponível no momento.',show_alert=True)

    @protected
    async def id_command(self, update, context):
        await safe_reply(update.effective_message, 
            f"<b>Identificadores</b>\nUsuário: <code>{update.effective_user.id}</code>\nGrupo: <code>{update.effective_chat.id}</code>", parse_mode="HTML")

    @protected
    async def groups_command(self, update, context):
        if update.effective_chat.type != "private":
            raise ValueError("Open /groups in a private chat with this bot.")
        await self.choose(update.effective_message)

    @protected
    async def chat_shared(self, update, context):
        shared = update.effective_message.chat_shared
        if update.effective_chat.type != "private" or not shared or shared.request_id != 812:
            return
        cfg = await self.s.register(update.effective_user.id, shared.chat_id)
        await self.s.db.select_group(update.effective_user.id, shared.chat_id)
        await self.refresh_private_commands(update.effective_user.id)
        await safe_reply(update.effective_message, "Group verified and linked.", reply_markup=ReplyKeyboardRemove())
        text, markup = await self.content_panel(cfg)
        await safe_reply(update.effective_message, text, parse_mode="HTML", reply_markup=markup)

    @protected
    async def panel_command(self, update, context):
        if update.effective_chat.type == "private":
            groups = await self.s.user_groups(update.effective_user.id)
            if groups:
                return await self.show_groups(update.effective_message, update.effective_user.id)
            cfg = getattr(self.s.voice, 'cfg', None)
            if cfg and cfg.ready:
                member = await self.s.bot.get_chat_member(cfg.chat_id, update.effective_user.id)
                if member.status not in ('left', 'kicked') and (
                        member.status != 'restricted' or getattr(member, 'is_member', False)):
                    text, markup = self.screen_panel(cfg.chat_id)
                    return await safe_reply(update.effective_message, text, reply_markup=markup)
            return await self.show_groups(update.effective_message, update.effective_user.id)
        try:
            cid = await self.admin_group(update)
        except (ValueError, PermissionError):
            self.s.music.check_group(update.effective_chat.id, voice=True)
            text, markup = self.screen_panel(update.effective_chat.id)
            return await safe_reply(update.effective_message, text, reply_markup=markup)
        await safe_reply(update.effective_message, "Open the private control center to configure this group.",
            reply_markup=Markup([[Button("Open Control Center", url=f"https://t.me/{self.s.bot.username}?start=p_{cid}"),
                                  Button("Screen Controls", callback_data=f"sc:show:{cid}")]]))

    @protected
    async def panel_callback(self, update, context):
        query = update.callback_query
        if not query or not query.message or query.message.chat.type != "private" or query.message.chat.id != query.from_user.id:
            raise PermissionError("The control center is available only in your private chat.")
        data = query.data or ""
        if data.startswith("home:"):
            await query.answer()
            if data == "home:groups":
                await self.show_groups(query.message, query.from_user.id, edit=True)
            elif data == "home:choose":
                await self.choose(query.message)
            elif data == "home:help":
                await self._help_publisher().send_link(query.message, context.application, query.message.chat.id)
            elif data == "home:info":
                await safe_reply(query.message, 'MediaGuard\nGroup management, XP, music and voice.\nUse /help for available commands.')
            else:
                raise ValueError("Unknown menu action.")
            return
        if data.startswith('v:'):
            match_section=re.fullmatch(r'v:(-\d+):(general|content|media|appearance|system)',data)
            if not match_section:raise ValueError('Invalid panel section.')
            cid=int(match_section[1]);section=match_section[2]
            await self.s.require_admin(query.from_user.id,cid)
            cfg=await self.s.db.group(cid)
            if cfg is None:raise ValueError('Group unavailable.')
            await query.answer()
            body,keys=await self.content_panel(cfg,section)
            try:
                await query.edit_message_text(body,parse_mode='HTML',reply_markup=keys)
            except BadRequest as exc:
                if 'not modified' not in str(exc).lower():raise
            return
        match = re.fullmatch(r"p:(-\d+)", data)
        if match:
            cfg = await self.s.register(query.from_user.id, int(match[1]))
            await self.s.db.select_group(query.from_user.id, int(match[1]))
        else:
            match = re.fullmatch(r"c:(-\d+):(\d+):(enabled|delay_seconds|media|reports|news_enabled|games_enabled):([a-z_0-9]+)", data)
            if not match:
                raise ValueError("Invalid or expired button. Refresh the control center.")
            cid, version, key, value = int(match[1]), int(match[2]), match[3], match[4]
            await self.s.require_admin(query.from_user.id, cid)
            cfg = await self.s.db.group(cid)
            if not cfg:
                raise ValueError("This group is not registered.")
            if key == "media":
                if value not in MEDIA:
                    raise ValueError("Invalid media type.")
                media = list(cfg["media"])
                if value in media:
                    media.remove(value)
                else:
                    media.append(value)
                patch = {"media": media}
            else:
                if key == "delay_seconds":
                    try:
                        seconds = int(value)
                    except ValueError as exc:
                        raise ValueError("Invalid timer value.") from exc
                    patch = {key: seconds}
                else:
                    if value not in ("0", "1"):
                        raise ValueError("Invalid setting value.")
                    patch = {key: value == "1"}
            cfg = await self.s.apply(query.from_user.id, cid, patch, version)
            if key == 'news_enabled':
                await self.s.automation.configure(query.from_user.id,cid,'news',enabled=patch[key])
                cfg = await self.s.db.group(cid)
        await query.answer("Settings updated.")
        section = 'content' if data.startswith('c:') and key in ('news_enabled','games_enabled','reports') else 'general'
        text, markup = await self.content_panel(cfg, section)
        if query.message.photo:
            return await safe_reply(query.message, text, parse_mode="HTML", reply_markup=markup)
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise

    @protected
    async def delc(self, update, context):
        cid = await self.admin_group(update)
        arg = context.args[0].lower() if context.args else "status"
        cfg = await self.s.db.group(cid)
        if arg == "status":
            thread = update.effective_message.message_thread_id if update.effective_chat.type != "private" else None
            # Keep the existing Arabic announcement and all original /delc settings.
            await self.s.announce(cfg, thread)
            worker = getattr(self.s, 'moderation', None)
            if worker is not None and hasattr(worker, 'status_counts'):
                counts = await worker.status_counts(cid)
                tick = getattr(worker, 'last_tick_at', 0.0)
                age = f'{max(0, int(time.time() - tick))}s' if tick else 'aguardando'
                detail = (f"/delc | Pendentes: {counts['pending']} | Vencidas: {counts['due']} "
                          f"| Em retry: {counts['retrying']} | Worker: {age}")
            else:
                detail = '/delc | Worker: inicializando'
            await safe_reply(update.effective_message, detail)
            return
        patch = {"enabled": False} if arg in ("off", "0") else {"enabled": True, "delay_seconds": parse_duration(arg)}
        await self.s.apply(update.effective_user.id, cid, patch)

    @protected
    async def types(self, update, context):
        cid = await self.admin_group(update)
        if not context.args:
            raise ValueError("Use /types photo video sticker animation. Available: " + ", ".join(MEDIA))
        await self.s.apply(update.effective_user.id, cid, {"media": [x.lower() for x in context.args]})

    @protected
    async def switches(self, update, context):
        cid = await self.admin_group(update)
        command = update.effective_message.text.split()[0].split("@")[0][1:]
        key = {"news": "news_enabled", "games": "games_enabled", "reports": "reports"}[command]
        arg = context.args[0].lower() if context.args else "status"
        if arg == "status":
            cfg = await self.s.db.group(cid)
            return await safe_reply(update.effective_message, f"{command.upper()}: {'ON' if cfg[key] else 'OFF'}")
        if command == "news" and arg == "now":
            if not self.s.gate.allow(("manualnews", cid), 1, 60):
                raise ValueError("Wait one minute before another manual news request.")
            published = await self.s.news.cycle(cid)
            return await safe_reply(update.effective_message, "An article was published." if published else "No new eligible articles are available, or news is disabled.")
        if arg not in ("on", "off"):
            raise ValueError(f"Use /{command} on, /{command} off, or /{command} status.")
        await self.s.apply(update.effective_user.id, cid, {key: arg == "on"})

    @protected
    async def antidelete(self, update, context):
        cid = await self.admin_group(update)
        args = [x.lower() for x in context.args]
        private = update.effective_chat.type == 'private'
        if not args or args[0] in ('list','status'):
            rows = await self.s.db.query('SELECT user_id FROM media_exemptions WHERE chat_id=? AND enabled=1 ORDER BY user_id LIMIT 100', (cid,))
            heading = 'PROTECTED MEDIA USERS' if private else 'المستخدمون المحميون من حذف الوسائط'
            text = '\n'.join(f"<code>{row['user_id']}</code>" for row in rows) or ('None.' if private else 'لا يوجد مستخدمون محميون.')
            return await safe_reply(update.effective_message, f'<b>{heading}</b>\n\n{text}',parse_mode='HTML')
        if len(args) > 2 or not re.fullmatch(r'[1-9]\d{0,18}',args[0]) or int(args[0]) > 2**63-1:
            raise ValueError('Use /antidelete USER_ID on, /antidelete USER_ID off, or /antidelete list.')
        user_id = int(args[0])
        action = args[1] if len(args) == 2 else 'on'
        if action not in ('on','off'): raise ValueError('Use on to protect or off to remove protection.')
        enabled = action == 'on'
        async with self.s.locks[cid]:
            await self.s.require_admin(update.effective_user.id,cid)
            if enabled:
                member = await self.s.bot.get_chat_member(cid,user_id)
                if member.status in ('left','kicked'):
                    raise ValueError('This ID does not belong to a current group member.')
            canceled = await self.s.db.set_exemption(cid,user_id,enabled,update.effective_user.id)
        logging.getLogger('media_guard').info('Isenção de exclusão %s | usuário protegido=%s | grupo=%s | administrador=%s | tarefas canceladas=%s', 'ativada' if enabled else 'removida', user_id,cid,update.effective_user.id,canceled)
        if private:
            text = f"ANTI-DELETE: {'ON' if enabled else 'OFF'} | User ID: {user_id} | Pending jobs canceled: {canceled}"
        else:
            text = f"حماية الوسائط: {'مفعّلة' if enabled else 'متوقفة'}\nالمستخدم: <code>{user_id}</code>\nمهام الحذف الملغاة: {canceled}"
        await safe_reply(update.effective_message, text,parse_mode='HTML')

    async def content_panel(self, cfg, section='general'):
        text, markup = self.panel(cfg,section)
        rows = list(markup.inline_keyboard)
        if section=='content':
            lines=[]
            for kind in KINDS:
                state=await self.s.automation.settings(cfg['chat_id'],kind)
                interval=Interval(state['interval_min'],state['interval_max']).label()
                name='Quote' if kind=='philosophy' else kind.title()
                lines.append(f'{name}: {"On" if state["enabled"] else "Off"} · {interval}')
                if kind!='news':
                    rows.insert(-3,[Button(f'{name}: {"On" if state["enabled"] else "Off"}',
                                        callback_data=f'a:{cfg["chat_id"]}:{kind}:{int(not state["enabled"])}')])
            text += '\n\n<b>Publication Schedules</b>\n'+'\n'.join(lines)
            text += '\nEdit intervals using /f 1h, /news 5m, /quiz 10m or /automation.'
        if not hasattr(self,'_panel_telegraph_v6140'):
            from .panel_telegraph_v6140 import PanelTelegraph
            self._panel_telegraph_v6140=PanelTelegraph(self.s)
        link=await self._panel_telegraph_v6140.url(cfg['chat_id'],cfg['title'])
        if link:
            text='<a href="'+escaped(link)+'">Control Center</a>\n'+text
        return text,Markup(rows)

    @protected
    async def content_callback(self, update, context):
        query = update.callback_query
        if not query or not query.message or query.message.chat.type != 'private' or query.message.chat.id != query.from_user.id:
            raise PermissionError('Use publication controls in your private control center.')
        match = re.fullmatch(r'a:(-\d+):(quiz|philosophy|memes|facts|debate|videonews|headlines|cyber|science|history|brain):([01])',query.data or '')
        if not match: raise ValueError('Invalid publication control.')
        cid, kind, active = int(match[1]), match[2], match[3] == '1'
        await self.s.automation.configure(query.from_user.id,cid,kind,enabled=active)
        await query.answer('Publication settings updated.')
        cfg = await self.s.db.group(cid)
        text, markup = await self.content_panel(cfg,'content')
        await query.edit_message_text(text,parse_mode='HTML',reply_markup=markup)

    async def delivery(self, message, cid, kind, difficulty=None):
        if not self.s.gate.allow(('manual_content',cid,kind),1,20):
            raise ValueError('Wait 20 seconds before another publication request.')
        try:
            sent = await self.s.automation.publish(cid,kind,difficulty=difficulty)
        except SourceUnavailable as exc:
            await self.s.errors.record('content_'+kind,exc,cid)
            return await safe_reply(message, 'The online source or translation service is temporarily unavailable. The previous publication was preserved. Details: /errors.')
        if kind == 'quiz' and sent: return None
        # MG25_F_NOW_SILENT: a successful /f now already sent its photo.
        if kind == 'philosophy' and sent:
            return None
        return await safe_reply(message, 'Publication sent.' if sent else 'No new eligible content is available, or this module is disabled.')

    @protected
    async def content_command(self, update, context):
        command = update.effective_message.text.split()[0].split('@')[0][1:].lower()
        kind = {'shitpost':'memes','memes':'memes','f':'philosophy','news':'news','quiz':'quiz','facts':'facts','debate':'debate', 'videonews':'videonews', 'headlines':'headlines', 'cyber':'cyber', 'science':'science', 'history':'history', 'brain':'brain'}[command]
        args = [x.lower() for x in context.args]
        arg = args[0] if args else ('now' if kind == 'quiz' else 'status')
        if kind == 'quiz' and arg in ('write','written'):
            return await self.s.written_quiz.start(update, context)
        if kind == 'quiz' and arg in ('mode','modes'):
            return await self.s.written_quiz.menu(update)
        if kind in ('quiz','brain') and arg in ('now', *DIFFICULTIES) and (not args or arg in DIFFICULTIES):
            chat = update.effective_chat
            if chat.type not in ('group','supergroup') or not update.effective_user or update.effective_message.sender_chat:
                raise ValueError('Play quizzes inside a group using your personal account.')
            await self.s.games.available(chat.id)
            return await self.delivery(update.effective_message,chat.id,'quiz',arg if arg in DIFFICULTIES else None)
        cid = await self.admin_group(update)
        if arg == 'status':
            state = await self.s.automation.settings(cid,kind)
            interval = Interval(state['interval_min'],state['interval_max']).label()
            level = state['options'].get('difficulty','random')
            text = f"{kind.upper()}: {'ON' if state['enabled'] else 'OFF'} | Interval: {interval}"
            if kind == 'quiz': text += f' | Difficulty: {level}'
            return await safe_reply(update.effective_message, text)
        if arg == 'now': return await self.delivery(update.effective_message,cid,kind)
        if len(args) > (2 if kind == 'quiz' else 1):
            raise ValueError('Use one interval and, for quizzes, an optional difficulty.')
        difficulty = args[1] if len(args) == 2 and kind == 'quiz' else None
        interval = None if arg in ('on','off') else parse_interval(arg)
        keywords = {'enabled':arg != 'off', 'interval':interval, 'difficulty':difficulty}
        if update.effective_chat.type != 'private': keywords['thread_id'] = update.effective_message.message_thread_id
        state = await self.s.automation.configure(update.effective_user.id,cid,kind,**keywords)
        label = Interval(state['interval_min'],state['interval_max']).label()
        await safe_reply(update.effective_message, f"{kind.upper()}: {'ON' if state['enabled'] else 'OFF'} | Interval: {label}. Use /{command} now to publish immediately.")

    @protected
    async def call_command(self, update, context):
        cid = await self.admin_group(update)
        mode = (context.args[0].lower() if context.args else 'status')
        if mode not in ('join','auto','leave','status'):
            raise ValueError('Use /call join, /call auto, /call leave, or /call status.')
        if mode == 'status':
            return await safe_reply(update.effective_message, self.s.voice.status())
        if mode == 'leave':
            await self.s.screen.stop()
            await self.s.music.stop()
        state = await self.s.voice.set_mode(cid, 'off' if mode == 'leave' else mode)
        await safe_reply(update.effective_message, state + '\nThe voice worker applies changes asynchronously; Telegram flood limits are respected.')

    @protected
    async def music_request(self, update, context):
        """Send immediate acknowledgement, then look up / download off the update path."""
        msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
        if (not msg or not chat or chat.type not in ('group', 'supergroup')
                or not user or msg.sender_chat):
            raise ValueError('Use music commands in the configured group with your own account.')
        name = msg.text.split()[0].split('@')[0][1:].lower()
        query = ' '.join(context.args).strip()
        if not query:
            raise ValueError(f'Use /{name} song name, YouTube URL or SoundCloud URL.')
        cid = chat.id
        self.s.music.check_group(cid, voice=(name == 'play'))
        if not self.s.gate.allow(('music', user.id), 2, 45):
            raise ValueError('Music rate limit: wait before requesting another song.')
        status = await safe_reply(msg, 'Music · Searching\nLooking for your track...'
                                  if name == 'play' else
                                  'Music · Preparing\nDownloading audio and cover...')

        async def work():
            try:
                if name == 'play':
                    from .media_suite_v62722 import enqueue_compatible  # MG_MEDIA_SUITE_V62722
                    # MG30_PLAY_NAME_RESOLVER: bind on the live instance, after legacy wrappers.
                    from .music_name_resolver_v62830 import install_for_music as _install_name_resolver30
                    _install_name_resolver30(self.s.music)
                    # MG31_PLAY_NAME_TO_PUBLIC_URL: convert a name to a public URL before legacy lookup.
                    from .music_name_route_v62831 import enqueue_approved as _enqueue_name31
                    # MG33_MUSIC_VOICE_CORE: both name commands resolve to checked public tracks.
                    from .music_route_v62833 import play as _play33
                    track, position = await _play33(self.s.music, query, user.id, cid, enqueue_compatible)
                    output = (f'Music · Queued #{position}\n{track.title} — {track.artist}\n'
                              f'{track.source} | {track.duration // 60}:{track.duration % 60:02}')
                else:
                    from .music_route_v62833 import music as _music33
                    track = await _music33(self.s.music, query, user.id, cid, progress=status)
                    output = f'Music · Ready\n{track.title} — {track.artist}\n{track.source}'
                try:
                    await status.edit_text(output)
                except TelegramError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                from .music_media import MusicError
                if isinstance(exc, MusicError):
                    # A duration limit or an occupied call is not a code error.
                    message = 'Music · Unavailable\n' + str(exc)[:220]
                else:
                    ref = await self.s.errors.record('music_request', exc, cid)
                    message = f'Music · Unavailable\nReference: {ref}'
                try:
                    await status.edit_text(message)
                except TelegramError:
                    pass
        context.application.create_task(work(), name=f'music_{name}_{cid}_{msg.message_id}')

    @protected
    async def download_link(self, update, context):
        from .download_large_v6254 import handle_download
        return await handle_download(self, update, context)
        msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
        if not msg or not user or not chat or chat.type not in ('group', 'supergroup') or msg.sender_chat:
            raise ValueError('Use /download in the configured group using a personal account.')
        if chat.id != self.s.voice.cfg.chat_id:
            raise ValueError('Public downloads are restricted to the configured voice group.')
        await self.s.require_admin(user.id, chat.id)
        if len(context.args) != 1:
            raise ValueError('Use /download https://public.example/video or image link.')
        url = safe_link(context.args[0])
        if not self.s.gate.allow(('link_download', user.id), 1, 60):
            raise ValueError('Please wait one minute before downloading another file.')
        if not self.s.gate.allow(('link_download_group', chat.id), 3, 60):
            raise ValueError('Group download limit reached (three requests per minute).')
        status = await safe_reply(msg, 'Download · checking\nChecking the link and file size...')
        progress = ProgressNotice(status)

        async def worker():
            try:
                self.s.config.data_dir.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix='link_delivery_', dir=str(self.s.config.data_dir)) as tmp:
                    media = await self.s.links.retrieve(url, Path(tmp), progress)
                    media_items = media.items if isinstance(media, MediaBatch) else [media]
                    total_items = len(media_items)
                    delivered = 0
                    album_groups = 0
                    options = {'read_timeout': 120, 'write_timeout': 180}
                    # Telegram albums contain between 2 and 10 items. Deliver
                    # unsupported formats individually, in their original order.
                    index = 0
                    while index < total_items:
                        chunk = []
                        while index < total_items and len(chunk) < 10:
                            item = media_items[index]
                            is_photo = item.kind == 'photo' and item.file.suffix.lower() in ('.jpg', '.jpeg', '.png') and item.size <= 10 * 1024 * 1024
                            is_video = item.kind == 'video' and item.file.suffix.lower() == '.mp4'
                            if not (is_photo or is_video):
                                break
                            chunk.append(item)
                            index += 1
                        if len(chunk) >= 2:
                            await progress({'stage': 'uploading', 'completed': delivered,
                                            'total_items': total_items}, force=True)
                            with ExitStack() as stack:
                                album = []
                                for pos, item in enumerate(chunk):
                                    stream = stack.enter_context(item.file.open('rb'))
                                    caption = f'DOWNLOAD | Gallery\nMedia: {total_items}\nTotal size: {human_size(media.size)}' if pos == 0 else None
                                    if item.kind == 'photo':
                                        album.append(InputMediaPhoto(stream, caption=caption))
                                    else:
                                        album.append(InputMediaVideo(stream, caption=caption,
                                                                     supports_streaming=True))
                                await self.s.bot.send_media_group(chat.id, album, **options)
                            album_groups += 1
                            delivered += len(chunk)
                            for item in chunk:
                                item.file.unlink(missing_ok=True)
                            await progress({'stage': 'uploading', 'completed': delivered,
                                            'total_items': total_items}, force=True)
                            continue
                        if chunk:
                            item = chunk[0]
                        else:
                            item = media_items[index]
                            index += 1
                        await progress({'stage': 'uploading', 'completed': delivered,
                                        'total_items': total_items}, force=True)
                        caption = (f'DOWNLOAD | {item.title[:170]}\n'
                                   f'Size: {human_size(item.size)}'
                                   + (f'\nItem: {delivered + 1}/{total_items}' if total_items > 1 else ''))
                        with item.file.open('rb') as stream:
                            if item.kind == 'photo' and item.file.suffix.lower() in ('.jpg','.jpeg','.png') and item.size <= 10 * 1024 * 1024:
                                await self.s.bot.send_photo(chat.id, stream, caption=caption, **options)
                            elif item.kind == 'animation' and item.size <= 45 * 1024 * 1024:
                                await self.s.bot.send_animation(chat.id, stream, caption=caption, **options)
                            elif item.kind == 'video' and item.file.suffix.lower() == '.mp4':
                                await self.s.bot.send_video(chat.id, stream, caption=caption,
                                                            supports_streaming=True, **options)
                            else:
                                await self.s.bot.send_document(chat.id, stream, caption=caption,
                                                               filename=item.file.name, **options)
                        delivered += 1
                        item.file.unlink(missing_ok=True)
                    truncated = isinstance(media, MediaBatch) and media.truncated
                    photos = sum(item.kind == 'photo' for item in media_items)
                    videos = sum(item.kind == 'video' for item in media_items)
                    result = (f'DOWNLOAD | {"PARTIAL" if truncated else "COMPLETED"}\n'
                              f'Files sent: {delivered}\n'
                              f'Photos: {photos} | Videos: {videos}\n'
                              f'Total size: {human_size(media.size)}\n'
                              f'Telegram albums: {album_groups}')
                    if truncated:
                        result += '\nNote: Some items exceeded limits or were unavailable.'
                    try:
                        await status.edit_text(result)
                    except TelegramError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                ref = await self.s.errors.record('link_download', exc, chat.id)
                try:
                    await status.edit_text(f'Download · failed\n{str(exc)[:240]}\nReference: {ref}')
                except TelegramError:
                    pass

        context.application.create_task(worker(), name=f'link_download_{chat.id}_{msg.message_id}')

    def screen_panel(self, cid):
        """Controls shared with members and admins, scoped to the voice group."""
        text = ('Screen · playback controls\n'
                + self.s.screen.status() + '\n\n'
                'Start: /screen HTTPS_URL\n'
                'Photo: /screen photo HTTPS_URL 45\n'
                'Local movie: /screen file Movie.mp4 (read-only, admin)\n'
                'Telegram video: /screen upload (private transfer)\n'
                'Seek: /screen seek 01:30\n'
                'Next profile: /screen optimize auto|quality|balanced|stable\n'
                'Temporary downloads are deleted; local library movies remain intact.')
        action = lambda key: f'sc:{key}:{cid}'
        rows = [
            [Button('BACK 30s', callback_data=action('b30')),
             Button('BACK 10s', callback_data=action('b10')),
             Button('FORWARD 10s', callback_data=action('f10'))],
            [Button('FORWARD 30s', callback_data=action('f30')),
             Button('NEXT ITEM', callback_data=action('next'))],
            [Button('PAUSE', callback_data=action('pause')),
             Button('RESUME', callback_data=action('resume')),
             Button('STOP', callback_data=action('stop'))],
            [Button('UPLOAD MP4 (PRIVATE)', callback_data=action('upload'))],
            [Button('REFRESH STATUS', callback_data=action('show'))],
        ]
        return text, Markup(rows)

    async def screen_action(self, action, args=()):
        if action in ('forward', 'back'):
            if len(args) != 1:
                raise ValueError('Use /screen forward 10 or /screen back 10.')
            seconds = parse_timestamp(args[0])
            if not 1 <= seconds <= 3600:
                raise ValueError('Relative seek must be between 1 and 3600 seconds.')
            return self.s.screen.move(seconds if action == 'forward' else -seconds)
        if action == 'seek':
            if len(args) != 1:
                raise ValueError('Use /screen seek 01:30.')
            return self.s.screen.move(parse_timestamp(args[0]), absolute=True)
        if args:
            raise ValueError(f'Unexpected arguments for /screen {action}.')
        if action == 'stop':
            done = await self.s.screen.stop()
            return 'Screen stopped' if done else 'Screen idle'
        if action == 'next':
            return self.s.screen.next_item()
        if action == 'pause':
            return await self.s.screen.pause()
        if action == 'resume':
            return await self.s.screen.resume()
        raise ValueError('Unknown screen action.')

    @protected
    async def screencover_command(self, update, context):
        msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
        if not msg or not chat or not user or chat.type not in ('group', 'supergroup'):
            raise ValueError('Use /screencover in the configured voice group.')
        self.s.music.check_group(chat.id, voice=True)
        if not await self.is_admin(update):
            raise PermissionError('Only a group administrator can configure the screen cover.')
        args = list(context.args or [])
        if not args or (len(args) == 1 and args[0].lower() == 'status'):
            return await safe_reply(msg, self.s.screen.dashboard.cover_status())
        if len(args) != 1:
            raise ValueError('Use /screencover HTTPS_IMAGE_URL | off | status.')
        if self.s.screen.busy:
            raise ValueError('Stop the current screen broadcast before changing its cover.')
        result = await self.s.screen.dashboard.configure_cover(args[0])
        return await safe_reply(msg, result)

    @protected
    async def screen_command(self, update, context):
        msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
        if not msg or not chat or not user or msg.sender_chat or chat.type not in ('group', 'supergroup'):
            raise ValueError('Use /screen in the configured Telegram group.')
        self.s.music.check_group(chat.id, voice=True)
        args = list(context.args or [])
        action = args[0].lower() if args else 'status'
        if action == 'status':
            return await safe_reply(msg, self.s.screen.status().replace('SCREEN | ', 'Screen · ', 1))
        if action in ('panel', 'controls'):
            text, markup = self.screen_panel(chat.id)
            return await safe_reply(msg, text, reply_markup=markup)
        if action in ('forward', 'back', 'seek', 'next', 'stop', 'pause', 'resume'):
            if not self.s.gate.allow(('screen_control', user.id), 1, 2):
                raise ValueError('Wait two seconds before another screen control.')
            result = await self.screen_action(action,args[1:])
            if action == 'stop' and result == 'Screen stopped':
                if user.username:
                    result = 'Screen stopped by @' + user.username + '.'
                else:
                    result = 'Screen stopped by <a href="tg://user?id='+str(user.id)+'">'+escaped(user.full_name)+'</a>.'
                return await safe_reply(msg,result,parse_mode='HTML')
            return await safe_reply(msg,result)
        if action in ('optimize', 'optimise'):
            if len(args) == 1 or (len(args) == 2 and args[1].lower() == 'status'):
                return await safe_reply(msg, self.s.screen.profile_status())
            if len(args) != 2:
                raise ValueError('Use /screen optimize auto|quality|balanced|stable.')
            if not self.s.gate.allow(('screen_optimize', chat.id), 1, 10):
                raise ValueError('Wait ten seconds between quality changes.')
            return await safe_reply(msg, self.s.screen.set_optimization(args[1]))
        # BEHANC_SCREEN82 | Admin-only, no-copy local movie playback.
        if action == 'file':
            if len(args) < 2:
                raise ValueError('Use /screen file movie.mp4 (file stored in the configured library).')
            if not await self.is_admin(update):
                raise PermissionError('Only a group administrator can play local movie files.')
            if self.s.screen.busy:
                raise ValueError('A screen broadcast is already active.')
            from .screen_long_v62882 import select_movie
            movie = select_movie(' '.join(args[1:]))
            if not self.s.gate.allow(('screen_start', chat.id), 1, 25):
                raise ValueError('Wait 25 seconds between screen starts.')
            status = await safe_reply(msg, 'Screen · Preparing local movie at original profile...')
            try:
                await self.s.screen.start(movie, status)
            except Exception:
                try:
                    await status.delete()
                except TelegramError:
                    pass
                raise
            return
        if action == 'upload':
            if len(args) != 1:
                raise ValueError('Use /screen upload, then send an MP4 in the bot private chat.')
            if self.s.screen.busy:
                raise ValueError('Another screen stream is active. Use /screen stop first.')
            if not self.s.gate.allow(('screen_upload_grant', user.id), 1, 15):
                raise ValueError('Wait 15 seconds before opening another upload session.')
            token = self.upload_inbox.create(user.id, chat.id)
            self.upload_selection[user.id] = token
            uri = f'https://t.me/{self.s.bot.username}?start=upload_{token}'
            return await safe_reply(msg,
                'Screen · upload\nOpen the private chat, press START and send one MP4 '
                f'(até {upload_limit_bytes() // (1024*1024)} MiB). '
                'Arquivo temporário eliminado após a transmissão.',
                reply_markup=Markup([[Button('Send MP4 privately', url=uri)]]))
        is_photo = action == 'photo'
        is_fast = action == 'fast'
        if is_photo:
            if len(args) not in (2, 3):
                raise ValueError('Use /screen photo HTTPS_URL [5-300 seconds].')
            link = safe_link(args[1])
            seconds = photo_duration(args[2]) if len(args) == 3 else None
        else:
            if is_fast:
                if len(args) != 2:
                    raise ValueError('Use /screen fast HTTPS_URL for buffered playback (may use lower resolution).')
                link = safe_link(args[1])
            else:
                if len(args) != 1:
                    raise ValueError('Use /screen HTTPS_URL or /screen photo HTTPS_URL 45.')
                link = safe_link(args[0])
            seconds = None
        if self.s.screen.busy:
            raise ValueError('A screen broadcast is already active. Use /screen stop.')
        from .mega_media import is_mega_folder_url, MegaMedia
        if is_mega_folder_url(link):
            if not self.s.gate.allow(('mega_browse', user.id), 1, 15):
                raise ValueError('Wait before opening another MEGA folder browser.')
            status = await safe_reply(msg, 'Screen · Mega folders\nLoading folder hierarchy...')
            try:
                extractor = self.s.link_media if hasattr(self.s, 'link_media') else None
                if extractor is None:
                    from .link_media import LinkMedia
                    extractor = LinkMedia(self.s, mode='screen')
                bridge = MegaMedia(extractor.max_bytes, extractor.max_items)
                tree = await bridge.tree(link)
                if isinstance(tree, tuple) and tree:
                    tree = tree[0]
                if isinstance(tree, list):
                    tree = {'nodes': tree}
                session = self.mega_browser.create(url=link, chat_id=chat.id, user_id=user.id, tree=tree)
                text, rows = session.display(session.root)
                await status.edit_text(text, reply_markup=self._mega_keyboard(rows))
            except Exception:
                try: await status.delete()
                except TelegramError: pass
                raise
            return
        if not self.s.gate.allow(('screen_start', chat.id), 1, 25):
            raise ValueError('Wait 25 seconds between screen starts.')
        status = await safe_reply(msg, 'Screen · Preparing\nChecking public media source...')
        try:
            await self.s.screen.start(link, status, photo_seconds=seconds, photo_only=is_photo, fast=is_fast)
        except Exception:
            try:
                await status.delete()
            except TelegramError:
                pass
            raise

    @protected
    async def mega_browser_callback(self, update, context):
        q = update.callback_query
        if not q or not q.message or not q.data:
            raise ValueError('Invalid MEGA selection.')
        parts = q.data.split(':')
        if len(parts) not in (4, 5) or parts[0] != 'mb':
            raise ValueError('Invalid MEGA selection.')
        _, token, action, value = parts[:4]
        chat = q.message.chat
        if chat.type not in ('group', 'supergroup'):
            raise PermissionError('MEGA folder selection is restricted to the source group.')
        self.s.music.check_group(chat.id, voice=True)
        session = self.mega_browser.get(token, chat.id)
        if q.from_user.id != session.creator:
            raise PermissionError('Only the person who opened this folder may select playback.')
        await q.answer()
        if action == 'x':
            self.mega_browser.close(token)
            return await q.edit_message_text('Screen · selection cancelled')
        index = int(value)
        leaf_choice = None
        if action in ('o', 'p'):
            if not 0 <= index < len(session.nodes):
                raise ValueError('Invalid folder.')
            # A leaf album with playable files launches exactly its own files.
            # A folder containing subfolders always opens the navigator.
            if action == 'o' and index != session.root:
                leaf_choice = session.leaf_playback(index)
            if leaf_choice is None:
                page = int(parts[4]) if action == 'p' and len(parts) == 5 else 0
                text, rows = session.display(index, page)
                try:
                    return await q.edit_message_text(text, reply_markup=self._mega_keyboard(rows))
                except BadRequest as exc:
                    if 'not modified' not in str(exc).lower(): raise
                    return
        selected = 'here' if leaf_choice else {'f':'one', 'h':'here', 'a':'all'}.get(action)
        if selected is None:
            raise ValueError('Unsupported MEGA action.')
        if self.s.screen.busy:
            raise ValueError('A screen broadcast is already active.')
        if not self.s.gate.allow(('screen_start', chat.id), 1, 25):
            raise ValueError('Wait 25 seconds between screen starts.')
        choice = leaf_choice if leaf_choice is not None else session.selection(index, selected)
        await q.edit_message_text('Screen · selection ready\nPreparing selected media for the call...')
        try:
            await self.s.screen.start(session.url, q.message, mega_selection=choice)
        except Exception:
            text, rows = session.display(session.root)
            await q.edit_message_text(text + '\nSelection failed. Choose another folder.',
                reply_markup=self._mega_keyboard(rows))
            raise
        self.mega_browser.close(token)

    @protected
    async def screen_private_video(self, update, context):
        """DM-only, token-authorized Telegram MP4 delivery to one voice group."""
        msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
        if not msg or not chat or chat.type != 'private' or not user:
            return
        token = self.upload_selection.get(user.id)
        grant = self.upload_inbox.get(token, user.id) if token else None
        if not grant:
            return await safe_reply(msg, 'No pending upload. Use /screen upload in the voice group first.')
        if user.id in self.upload_in_flight:
            raise ValueError('Your previous MP4 upload is still being processed.')
        self.upload_in_flight.add(user.id)
        folder = None
        try:
            if grant.chat_id != self.s.voice.cfg.chat_id:
                raise PermissionError('The configured voice group has changed. Start again.')
            member = await self.s.bot.get_chat_member(grant.chat_id, user.id)
            if member.status in ('left', 'kicked') or (
                    member.status == 'restricted' and not getattr(member, 'is_member', False)):
                raise PermissionError('You must still belong to the configured group.')
            media = msg.video or msg.document
            limit = upload_limit_bytes()
            validate_mp4_info(media, max_bytes=limit)
            if self.s.screen.busy:
                raise ValueError('The call is currently showing another video. Try later.')
            if self.s.music.current or self.s.music.queue:
                raise ValueError('Stop queued music before broadcasting an MP4.')
            self.s.config.data_dir.mkdir(parents=True, exist_ok=True)
            folder = Path(tempfile.mkdtemp(prefix='screen_inbox_', dir=str(self.s.config.data_dir)))
            path = folder / 'uploaded.mp4'
            progress = await safe_reply(msg, 'Screen · receiving video\nDownloading into temporary storage...')
            # The hosted Bot API cannot download files larger than 20 MB.
            # Use MTProto for large uploads, preserving the hosted path for
            # small transfers if the optional dependency is unavailable.
            if media.file_size <= 19 * 1024 * 1024:
                remote = await self.s.bot.get_file(media.file_id)
                await remote.download_to_drive(custom_path=path, read_timeout=150,
                                               connect_timeout=20, write_timeout=60)
            else:
                await download_private_mp4(
                    api_id=self.s.voice.cfg.api_id,
                    api_hash=self.s.voice.cfg.api_hash,
                    bot_token=self.s.config.token,
                    user_id=user.id,
                    message_id=msg.message_id,
                    expected_unique_id=media.file_unique_id,
                    destination=path,
                    max_bytes=limit,
                    progress_callback=be47_transfer_progress(progress))  # BE47_OPS_RUNTIME
            if not 0 < path.stat().st_size <= limit:
                raise ValueError('MP4 exceeded the private upload size limit.')
            # Container and actual video stream are inspected, not file name alone.
            from .call_media import probe_media
            data = await probe_media(path)
            streams = data.get('streams', [])
            if not any(entry.get('codec_type') == 'video' for entry in streams):
                raise ValueError('Uploaded MP4 does not have a valid video stream.')
            format_name = str(data.get('format', {}).get('format_name') or '')
            if 'mov' not in format_name and 'mp4' not in format_name:
                raise ValueError('The uploaded file is not a compatible MP4 container.')
            status = await self.s.bot.send_message(grant.chat_id,
                'Screen · upload ready\nPreparing a group-call broadcast...')
            await self.s.screen.start_uploaded(path, status)
            self.upload_inbox.consume(token, user.id)
            self.upload_selection.pop(user.id, None)
            folder = None  # Screen coroutine now owns this temporary directory.
            try:
                await progress.edit_text('Screen · Accepted\nMP4 added to the group call. '
                                         'The temporary file will be deleted after playback.')
            except TelegramError:
                pass
        finally:
            self.upload_in_flight.discard(user.id)
            if folder is not None:
                await asyncio.to_thread(shutil.rmtree, folder, True)

    @protected
    async def screen_callback(self, update, context):
        query = update.callback_query
        if not query or not query.message:
            raise ValueError('Invalid screen control.')
        match = re.fullmatch(r'sc:(show|upload|b10|b30|f10|f30|next|pause|resume|stop):(-\d+)', query.data or '')
        if not match:
            raise ValueError('Invalid screen action.')
        action, cid = match[1], int(match[2])
        self.s.music.check_group(cid, voice=True)
        chat = query.message.chat
        if chat.type == 'private':
            member = await self.s.bot.get_chat_member(cid, query.from_user.id)
            if member.status in ('left', 'kicked') or (member.status == 'restricted' and not getattr(member, 'is_member', False)):
                raise PermissionError('You must belong to the configured voice group.')
        elif chat.id != cid or chat.type not in ('group', 'supergroup'):
            raise PermissionError('Screen controls are restricted to their group.')
        if action == 'upload':
            if self.s.screen.busy:
                raise ValueError('Another screen broadcast is already active.')
            if not self.s.gate.allow(('screen_upload_grant', query.from_user.id), 1, 15):
                raise ValueError('Wait 15 seconds before another upload session.')
            token = self.upload_inbox.create(query.from_user.id, cid)
            self.upload_selection[query.from_user.id] = token
            uri = f'https://t.me/{self.s.bot.username}?start=upload_{token}'
            await query.answer('Open the private-chat upload link in the new message.')
            await self.s.bot.send_message(cid,
                f'Screen · envio privado\nEnvie um MP4 de até {upload_limit_bytes() // (1024*1024)} MiB.',
                reply_markup=Markup([[Button('UPLOAD YOUR MP4', url=uri)]]))
            return
        if action == 'show':
            await query.answer('Screen status refreshed.')
            text, markup = self.screen_panel(cid)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except BadRequest as exc:
                if 'not modified' not in str(exc).lower():
                    raise
            return
        if not self.s.gate.allow(('screen_control', query.from_user.id), 1, 2):
            return await query.answer('Wait two seconds between controls.', show_alert=True)
        commands = {'b10':('back', ('10',)), 'b30':('back', ('30',)),
                    'f10':('forward', ('10',)), 'f30':('forward', ('30',)),
                    'next':('next', ()), 'pause':('pause', ()),
                    'resume':('resume', ()), 'stop':('stop', ())}
        command, arguments = commands[action]
        result = await self.screen_action(command, arguments)
        await query.answer(result[:180])

    @protected
    async def music_status(self, update, context):
        chat = update.effective_chat
        if not chat or chat.type not in ('group', 'supergroup'):
            raise ValueError('Run this command in the configured voice group.')
        self.s.music.check_group(chat.id)
        command = update.effective_message.text.split()[0].split('@')[0][1:]
        text = self.s.music.queue_text() if command == 'queue' else self.s.music.status()
        await safe_reply(update.effective_message, text)

    @protected
    async def music_control(self, update, context):
        cid = await self.admin_group(update)
        self.s.music.check_group(cid, voice=True)
        command = update.effective_message.text.split()[0].split('@')[0][1:]
        if command == 'pause':
            await self.s.music.pause()
            result = 'Music · Paused.'
        elif command == 'resume':
            await self.s.music.resume()
            result = 'Music · Resumed.'
        elif command == 'skip':
            await self.s.music.skip()
            result = 'Music · Skipping current track.'
        elif command == 'stop':  # MG29_MUSIC_GROUP_FAST_62829
            sent = await self.s.music_yesorno.ask(cid,update.effective_user.id,source='manual')
            if sent:
                return None
            return await safe_reply(update.effective_message,'Music · Nenhuma faixa ativa ou confirmação pendente.')
        elif command == 'volume':
            if len(context.args) != 1 or not context.args[0].isdigit():
                raise ValueError('Use /volume 1-200.')
            value = int(context.args[0])
            await self.s.music.volume(value)
            result = f'Volume set to {value}.'
        elif command == 'playtime':
            if not context.args:
                result = f'Play limit: {self.s.music._limit or "full track"} seconds.'
            else:
                value = context.args[0].strip().lower()
                if value in ('off', '0'):
                    seconds = 0
                else:
                    seconds = parse_duration(value)
                    if seconds > 7200:
                        raise ValueError('Maximum playback limit is 2 hours.')
                await self.s.music.set_limit(seconds)
                result = f'Play limit set to {seconds or "full track"} seconds.'
        else:
            raise ValueError('Unknown music control command.')
        await safe_reply(update.effective_message, result)

    @protected
    async def automation_command(self, update, context):
        cid = await self.admin_group(update)
        arg = context.args[0].lower() if context.args else 'status'
        if arg not in ('status','off'): raise ValueError('Use /automation status or /automation off.')
        lines = ['PUBLICATION SCHEDULES']
        for kind in KINDS:
            if arg == 'off': await self.s.automation.configure(update.effective_user.id,cid,kind,enabled=False)
            state = await self.s.automation.settings(cid,kind)
            label = Interval(state['interval_min'],state['interval_max']).label()
            lines.append(f"{kind.upper()}: {'ON' if state['enabled'] else 'OFF'} | {label}")
        await safe_reply(update.effective_message, '\n'.join(lines))

    @protected
    async def errors(self, update, context):
        cid = await self.admin_group(update)
        if context.args and context.args[0] == "clear":
            await self.s.db.execute("UPDATE errors SET resolved=1 WHERE chat_id=?", (cid,))
            return await safe_reply(update.effective_message, "Open errors marked as resolved. Future occurrences will reopen them.")
        rows = await self.s.db.query("SELECT * FROM errors WHERE chat_id=? AND resolved=0 ORDER BY last_at DESC LIMIT 8", (cid,))
        lines = ["<b>GROUP ERROR INDEX</b>"]
        lines.extend(f"<code>{row['fingerprint']}</code> | {escaped(row['category'])} | {row['occurrences']} occurrences\n{escaped(row['detail'][:180])}" for row in rows)
        if not rows:
            lines.append("No unresolved errors for this group. Global network errors are recorded in local logs.")
        await safe_reply(update.effective_message, "\n\n".join(lines), parse_mode="HTML")

    @protected
    async def report(self, update, context):
        cid = await self.admin_group(update)
        stats = await self.s.db.query("SELECT status,count(*) n FROM audit WHERE chat_id=? GROUP BY status", (cid,))
        queue = await self.s.db.query("SELECT count(*) n FROM pending WHERE chat_id=? AND kind='media'", (cid,), one=True)
        recent = await self.s.db.query("SELECT message_id,status FROM audit WHERE chat_id=? ORDER BY id DESC LIMIT 20", (cid,))
        lines = ["<b>MEDIA ACTIVITY | LAST 30 DAYS</b>"]
        lines += [f"{escaped(row['status'])}: {row['n']}" for row in stats]
        lines += [f"Queued media: {queue['n']}", "Recent IDs: " + (", ".join(f"{r['message_id']} ({escaped(r['status'])})" for r in recent) if recent else "none")]
        await safe_reply(update.effective_message, "\n".join(lines), parse_mode="HTML")

    @protected
    async def party_command(self, update, context):
        chat, user, msg = update.effective_chat, update.effective_user, update.effective_message
        if not chat or chat.type not in ('group', 'supergroup') or not user or not msg or msg.sender_chat:
            raise ValueError('Party commands are available only inside the configured voice group.')
        self.s.music.check_group(chat.id)
        if not self.s.gate.allow(('party', user.id), 3, 12):
            raise ValueError('Party rate limit: wait before your next command.')
        args = list(context.args or ())
        action = args.pop(0).lower() if args else 'pulse'
        if action in ('status', 'pulse'):
            result = self.s.party.status()
        elif action == 'challenge':
            result = self.s.party.challenge()
        elif action == 'pick':
            result = self.s.party.pick(' '.join(args))
        elif action == 'mood':
            result = self.s.party.mood(args[0] if args else None)
        elif action in ('vote', 'voteskip'):
            result = await self.s.party.vote_skip(user.id)
        else:
            raise ValueError('Use /party pulse|challenge|pick A | B|mood|vote.')
        await safe_reply(msg, result)

    @protected
    async def call_health(self, update, context):
        chat, msg = update.effective_chat, update.effective_message
        if not chat or chat.type not in ('group', 'supergroup') or not msg:
            raise ValueError('Use /callhealth in the configured voice group.')
        self.s.music.check_group(chat.id)
        voice = self.s.voice
        driver = voice.driver
        ownership = self.s.call_owner.status() if hasattr(self.s, 'call_owner') else {'owner': 'unknown'}
        details = driver.diagnostics() if driver and hasattr(driver, 'diagnostics') else {}
        resources = details.get('resources') or {}
        await safe_reply(msg, 'CALL | HEALTH\n' +
            f'Owner: {ownership["owner"]}\n' +
            # MG33_VOICE_HEALTH_TRUTH: local flag is not proof of Telegram presence.
            f'Connected locally: {voice.connected}\n' +
            f'Voice status: {voice.status().splitlines()[0][:200]}\n' +
            f'Worker alive: {details.get("alive", False)}\n' +
            f'Recovery in: {details.get("retry_in", 0)}s\n' +
            f'Last reason: {str(details.get("last_reason") or "none")[:80]}\n' +
            f'Worker RAM: {resources.get("rss_mb", "unavailable")} MB\n' +
            f'Configured FPS: {details.get("frame_rate_limit", "unavailable")}\n' +
            'Call status is not an estimate of the remote client bitrate.')

    @protected
    async def play(self, update, context):
        if update.effective_chat.type not in ("group", "supergroup") or not update.effective_user or update.effective_message.sender_chat:
            raise ValueError("Use game commands inside a group with your personal account.")
        cid = update.effective_chat.id
        command = update.effective_message.text.split()[0].split("@")[0][1:]
        if command == "ttt":
            return await self.s.games.start(update, command)
        await self.s.games.available(cid)
        if not self.s.gate.allow(("coinflip", update.effective_user.id), 2, 5):
            raise ValueError("Please wait before flipping the coin again.")
        if not hasattr(self, "_coin_engine"):
            from .coin_flip_v618 import CoinStickerEngine
            self._coin_engine = CoinStickerEngine(self.s.config.data_dir)
        await self._coin_engine.send(
            bot=self.s.bot,
            chat_id=cid,
            message_thread_id=getattr(update.effective_message, "message_thread_id", None),
        )

    @protected
    async def game_callback(self, update, context):
        await self.s.games.callback(update, context)

    async def membership(self, update, context):
        change = update.my_chat_member
        if not change or change.chat.type not in ("group", "supergroup"):
            return
        actor = change.from_user
        person = f"{actor.full_name} (ID {actor.id}" + (f", @{actor.username}" if actor.username else '') + ')'
        old_status, new_status = change.old_chat_member.status, change.new_chat_member.status
        logger = logging.getLogger('media_guard')
        if old_status in ('left','kicked') and new_status not in ('left','kicked'):
            logger.info('%s adicionou o bot ao grupo %s (ID %s)',person,change.chat.title,change.chat.id)
        elif new_status == 'administrator' and old_status != 'administrator':
            logger.info('%s promoveu o bot a administrador no grupo %s (ID %s)',person,change.chat.title,change.chat.id)
        if change.new_chat_member.status in ("left", "kicked"):
            logger.info('%s removeu o bot do grupo %s (ID %s)',person,change.chat.title,change.chat.id)
            await self.s.db.execute("UPDATE groups SET active=0 WHERE chat_id=?", (change.chat.id,))
            return
        await self.s.db.ensure_group(change.chat.id, change.chat.title or "")
        if change.new_chat_member.status == "administrator":
            try:
                await self.s.register(change.from_user.id, change.chat.id)
            except (PermissionError, ValueError):
                pass

    async def pin_service(self, update, context):
        message = update.effective_message
        if message and message.pinned_message and message.pinned_message.from_user and message.pinned_message.from_user.id == self.s.bot.id:
            state = await self.s.db.query("SELECT * FROM news_state WHERE chat_id=?", (message.chat.id,), one=True)
            if state and state["message_id"] == message.pinned_message.message_id:
                await self.s.db.enqueue(message.chat.id, message.message_id, "pin_notice", message.date.timestamp(),
                                        time.time()+30, message.message_thread_id, kind="service")

    def install(self, app, moderation):
        registry = {"start": self.start, "bot": self.start, "help": self.help_command, "tcover": self.tcover_command, "id": self.id_command,
                    "panel": self.panel_command, "groups": self.groups_command, "delc": self.delc,
                    "types": self.types, "antidelete":self.antidelete, "news": self.content_command, "games": self.switches,
                    "quiz": self.content_command, "f": self.content_command,
                    "shitpost": self.content_command, "memes": self.content_command, "facts": self.content_command,
                    "debate": self.content_command, "videonews":self.content_command,
                    "headlines":self.content_command, "cyber":self.content_command,
                    "science":self.content_command, "history":self.content_command,
                    "brain":self.content_command, "call":self.call_command,
                    "party":self.party_command, "callhealth":self.call_health,
                    "play":self.music_request, "music":self.music_request,
                    "download":self.download_link, "screen":self.screen_command,
                    "screencover":self.screencover_command,
                    "queue":self.music_status, "nowplaying":self.music_status,
                    "pause":self.music_control, "resume":self.music_control,
                    "skip":self.music_control, "stop":self.music_control,
                    "volume":self.music_control, "playtime":self.music_control,
                    "automation": self.automation_command,
                    "reports": self.switches, "errors": self.errors, "report": self.report}
        for name, handler in registry.items():
            app.add_handler(CommandHandler(name, handler))
        # BEHANC_V3_REBASE: self-contained /clear plus one 300s low-priority task.
        # No bot/main.py, bot/__main__.py or custom temp_cleanup.py is replaced.
        from .behanc_clear_v3 import command as _behanc_clear_v3
        from .behanc_maintenance_v3 import start_once as _behanc_maintenance_start_v3
        async def _behanc_clear_callback_v3(update, context):
            await _behanc_clear_v3(self.s, update, context, OWNER_ID)
        app.add_handler(CommandHandler('clear', _behanc_clear_callback_v3))
        _behanc_maintenance_start_v3(self.s)
        from .media_suite_v62722 import install_suite
        install_suite(self, app)  # MG_MEDIA_SUITE_V62722 registration
        from .dw_v62752 import register as register_dw_v62752
        register_dw_v62752(app, self.s)  # MG52_DW_INSTALL
        app.add_handler(CommandHandler(["ttt", "coin", "cf"], self.play))
        app.add_handler(CallbackQueryHandler(self.panel_callback, pattern=r"^(home:|p:|c:|v:)"))
        app.add_handler(CallbackQueryHandler(self.help_callback, pattern=r"^mghelp:[0-9]{1,3}$"))
        app.add_handler(CallbackQueryHandler(self.screen_callback, pattern=r"^sc:"))
        app.add_handler(CallbackQueryHandler(self.mega_browser_callback, pattern=r"^mb:"))
        app.add_handler(CallbackQueryHandler(self.content_callback, pattern=r"^a:"))
        app.add_handler(CallbackQueryHandler(self.game_callback, pattern=r"^g:"))
        app.add_handler(MessageHandler(
            filters.ChatType.PRIVATE & (filters.VIDEO | filters.Document.ALL),
            self.screen_private_video))
        app.add_handler(MessageHandler(filters.StatusUpdate.CHAT_SHARED, self.chat_shared))
        app.add_handler(ChatMemberHandler(self.membership, ChatMemberHandler.MY_CHAT_MEMBER))
        app.add_handler(MessageHandler(filters.StatusUpdate.PINNED_MESSAGE, self.pin_service), group=1)
        media = filters.PHOTO | filters.VIDEO | filters.Sticker.ALL | filters.ANIMATION | filters.VIDEO_NOTE | filters.VOICE | filters.AUDIO | filters.Document.ALL
        app.add_handler(MessageHandler(media, moderation.collect), group=2)

    async def publish_commands(self):
        for scope, entries in (
            (BotCommandScopeDefault(), COMMON),
            (BotCommandScopeAllPrivateChats(), COMMON),
            (BotCommandScopeAllGroupChats(), COMMON),
            (BotCommandScopeAllChatAdministrators(), COMMON + ADMIN),
            (BotCommandScopeChat(chat_id=OWNER_ID), COMMON + ADMIN + OWNER_ONLY),
        ):
            await self.s.bot.set_my_commands([BotCommand(name, description) for name, description in entries], scope=scope)
        await self.s.bot.set_chat_menu_button(menu_button=MenuButtonCommands())


def be47_transfer_progress(message):
    # BE47_OPS_RUNTIME: private DM progress; no group chatter, no unsafe HTML.
    last = [0.0, -1]
    async def show(current, total):
        now = time.monotonic()
        if total <= 0 or (now-last[0] < 3.0 and current < total):return
        percent = min(100, max(0, int(current*100/total)))
        if current < total and percent == last[1]:return
        last[:] = [now,percent]
        try:
            await message.edit_text(
                '<blockquote>screen / envio\n'
                f'Progresso: {percent}%\n'
                f'{current/(1024*1024):.1f} / {total/(1024*1024):.1f} MB'
                '</blockquote>', parse_mode='HTML', read_timeout=10)
        except Exception:
            __import__('bot.behanc_v62862.reporting', fromlist=('swallowed',)).swallowed('bot/handlers.py:1627')
    return show
