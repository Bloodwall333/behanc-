# MG42_INTEGRITY
"""/actv /acover /who /meow - isolated, bounded I/O Telegram commands.

No mutation of existing XP, gc or voice state; users must already have their
messages recorded by the group counter. The /actv goal is a daily target,
not a claim of user's availability or online status.
"""
from __future__ import annotations
from ..runtime_xp_v628424 import current_daily as current_daily424, activity_photos as activity_photos424  # BE424_RUNTIME_XP
from ..mg114_photos import photo_bytes as _mg114_photo_bytes  # MG114_PHOTO_IMPORT
import asyncio
from collections import defaultdict,deque
from datetime import datetime
from html import escape
import io
import json
import logging
import os
from pathlib import Path
import random
import sqlite3
import tempfile
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from telegram.ext import CommandHandler, ApplicationHandlerStop, filters
from telegram.error import BadRequest, TelegramError
from PIL import Image,ImageOps,ImageFile

from ..actv_glass_v62843.renderer import draw_scene

LOG=logging.getLogger('media_guard.activity_v6265')
MAX_PHOTO=2_000_000
# Compact tier pools: the indicated percent is the tier draw probability, not
# the official game capture rate or a claim about all Pokemon species.
POOLS={
 'common': [1,4,7,10,13,16,19,21,23,25,29,32,35,37,39,41,43,46,48,52,54,56,58,60,63,66,69,72,74,77,79,81,84,86,88,90,92,96,98,100,102,104,109,111,113,115,118,120,129,133,152,155,158],
 'uncommon': [2,5,8,17,20,22,26,28,33,36,38,44,45,47,53,59,61,67,70,73,78,82,85,93,97,103,105,112,117,122,125,127,130,134,135,136,149],
 'rare': [3,6,9,18,34,40,65,68,71,76,80,89,94,95,99,106,107,108,110,123,124,126,131,132,137,141,142,143,146,147,148,150],
 'legendary': [144,145,146,150,151,243,244,245,249,250,251,377,378,379,380,381,382,383,384,385,386],
}
TIER_CHOICES=('common','uncommon','rare','legendary')
TIER_WEIGHTS=(62,27,10,1)
TIER_CHANCE=dict(zip(TIER_CHOICES,TIER_WEIGHTS))


def choose_pokemon(rng=None):
    rng=rng or random.SystemRandom()
    tier=rng.choices(TIER_CHOICES,weights=TIER_WEIGHTS,k=1)[0]
    return rng.choice(POOLS[tier]),tier,TIER_CHANCE[tier]


def goal_for(chat_id):
    # Explicit, stable daily goal. No arbitrary activity percent estimation.
    raw=os.getenv('ACTV_DAILY_GOAL','100').strip()
    try:n=int(raw)
    except ValueError:n=100
    return max(10,min(10_000,n))


def local_day():
    try: tz=ZoneInfo(os.getenv('GC_TIMEZONE','America/Bahia'))
    except (ValueError,KeyError):tz=ZoneInfo('America/Bahia')
    return datetime.now(tz).strftime('%Y-%m-%d')


def read_daily(db_path, chat_id, user_id, day):
    if not Path(db_path).is_file():return 0,False
    conn=sqlite3.connect(f'file:{Path(db_path).resolve().as_posix()}?mode=ro',uri=True,timeout=3)
    try:
        conn.execute('PRAGMA query_only=ON')
        try:
            row=conn.execute('SELECT messages FROM gc_daily WHERE chat_id=? AND user_id=? AND day=?',
                     (int(chat_id),int(user_id),str(day))).fetchone()
        except sqlite3.OperationalError as exc:
            if 'no such table' in str(exc):return 0,False
            raise
        return (int(row[0]) if row else 0),True
    finally:conn.close()


def resolve_username(db_path, chat_id, username):
    if not Path(db_path).is_file():return None
    conn=sqlite3.connect(f'file:{Path(db_path).resolve().as_posix()}?mode=ro',uri=True,timeout=3)
    try:
        row=conn.execute('SELECT user_id,name,username FROM gc_users WHERE chat_id=? AND username=? COLLATE NOCASE ORDER BY last_at DESC LIMIT 1',
                        (int(chat_id),username.lstrip('@'))).fetchone()
        return (int(row[0]),str(row[1]),str(row[2])) if row else None
    except sqlite3.OperationalError:
        return None
    finally: conn.close()


def cover_file(base,chat_id):
    return Path(base)/'activity'/'covers'/(str(int(chat_id))+'.png')


def encode_cover(raw):
    if not (raw and len(raw)<=MAX_PHOTO):raise ValueError('Cover must be an image under 2 MB.')
    with Image.open(io.BytesIO(raw)) as pic:
        if pic.width*pic.height>10_000_000:raise ValueError('Image resolution too large.')
        if pic.format not in ('PNG','JPEG','WEBP'):raise ValueError('Use PNG, JPEG or WEBP.')
        photo=ImageOps.contain(ImageOps.exif_transpose(pic).convert('RGBA'),(520,520),Image.Resampling.LANCZOS)
        out=io.BytesIO();photo.save(out,'PNG',optimize=True)
        return out.getvalue()


def atomic_write(path,raw):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    fd,fn=tempfile.mkstemp(prefix='.acover_',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(raw);f.flush();os.fsync(f.fileno())
        os.replace(fn,path)
    finally:
        if os.path.exists(fn):os.unlink(fn)


class ActivityCommands:
    def __init__(self,service):
        self.s=service
        self.slots=asyncio.Semaphore(2)
        self.last={}
        self.profile_cache={}
        self.group_photo_cache={}  # MEDIAGUARD_GROUP_AVATAR_6269
        self.cat_history=defaultdict(lambda:deque(maxlen=16))
        self.pokemon_history=defaultdict(lambda:deque(maxlen=12))
        self._client=None
        self._cat_lock=asyncio.Lock()

    def install(self,app):
        # The command names are new and do not override unrelated handlers.
        app.add_handler(CommandHandler('actv',self.activity))
        # The private /start welcome and its mgstart: callbacks used group -100,
        # which MultiGroup.route_guard (filters.ALL, registered first) always
        # consumes: they could never run. Removed; /start is served by handlers.py.
        app.add_handler(CommandHandler('acover',self.cover_command))
        app.add_handler(CommandHandler('who',self.pokemon))
        app.add_handler(CommandHandler('meow',self.cat))
        try:
            from .. import handlers
            for cmd,desc in [('actv','Show observed daily message activity'),('who','Random Pokémon discovery'),('meow','Random cat picture')]:
                if not any(x[0]==cmd for x in handlers.COMMON):handlers.COMMON.append((cmd,desc))
            if not any(x[0]=='acover' for x in handlers.OWNER_ONLY):
                handlers.OWNER_ONLY.append(('acover','Configure group activity logo'))
        except Exception:
            LOG.debug('Unable to advertise activity commands in menu')

    # MG_PRIVATE_MENU_6271: restore the native vertical, colored /start menu.
    def _start_keyboard(self, bot):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        username = getattr(bot, 'username', None)
        if not username:
            raise ValueError('Bot username unavailable for Add To Group link')
        rows = [
            [InlineKeyboardButton('Adicionar Ao Grupo',
                                  url=f'https://t.me/{username}?startgroup=setup&admin=delete_messages+pin_messages',
                                  style='success')],
            [InlineKeyboardButton('Meus Grupos', callback_data='home:groups', style='primary')],
            [InlineKeyboardButton('Comandos', callback_data='home:help', style='primary')],
            [InlineKeyboardButton('Informações', callback_data='mgstart:info', style='primary')],
        ]
        return InlineKeyboardMarkup(rows)

    async def start_private(self, update, context):
        chat = update.effective_chat
        if not chat or chat.type != 'private':
            return
        # Do not intercept deep links used by the existing control panel or
        # private MP4 grants. Their authorization logic remains unchanged.
        args = list(getattr(context, 'args', None) or [])
        if args and (args[0].startswith('upload_') or
                     (args[0].startswith('p_-') and args[0][3:].isdigit())):
            return
        await context.bot.send_message(chat_id=chat.id, text='welcome _<',
                                       reply_markup=self._start_keyboard(context.bot),
                                       parse_mode=None)
        raise ApplicationHandlerStop

    async def start_menu_callback(self, update, context):
        query=update.callback_query
        if (not query or not query.message or
            query.message.chat.type != 'private' or
            query.message.chat.id != query.from_user.id):
            return
        if query.data == 'mgstart:info':
            await query.answer()
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
            keyboard=InlineKeyboardMarkup([[
                InlineKeyboardButton('Voltar', callback_data='mgstart:home', style='primary')
            ]])
            await query.edit_message_text('media guard\n\nnews · moderation · music · downloads · voice · group controls',
                                          reply_markup=keyboard, parse_mode=None)
            raise ApplicationHandlerStop
        if query.data == 'mgstart:home':
            await query.answer()
            await query.edit_message_text('welcome _<',
                                          reply_markup=self._start_keyboard(context.bot), parse_mode=None)
            raise ApplicationHandlerStop

    def _cooldown(self,key,seconds):
        now=time.monotonic()
        if now-self.last.get(key,-1e10)<seconds:return False
        self.last[key]=now
        if len(self.last)>1000:self.last={k:v for k,v in self.last.items() if now-v<120}
        return True

    async def _group_photo(self, chat_id, bot):
        from ..profile_photos_v62842 import photo_for_bot
        return await photo_for_bot(bot,chat_id,is_group=True)

    async def _photo(self,user_id):
        from ..profile_photos_v62842 import photo_for_bot
        return await photo_for_bot(self.s.bot,user_id)

    @staticmethod
    def _remote_photo_rejected(exc):
        # Telegram explicitly rejected a public remote image URL. It is safe to
        # retry with local bytes, unlike an ambiguous HTTP/TCP timeout.
        if not isinstance(exc, BadRequest):
            return False
        reason=str(exc).casefold()
        return ('failed to get http url content' in reason
                or 'failed to get http url' in reason
                or 'wrong file identifier/http url specified' in reason)

    async def _send_image(self, msg, context, *, photo, **kwargs):
        # The group deletes slash commands. Never attach the image to the
        # disappearing command message: use one direct send only.
        if hasattr(photo, 'seek'):
            photo.seek(0)
        options = dict(kwargs)
        topic = getattr(msg, 'message_thread_id', None)
        if topic is not None:
            options['message_thread_id'] = topic
        return await context.bot.send_photo(chat_id=msg.chat_id, photo=photo, **options)

    async def _notice(self, msg, context, text):
        # An invalid /actv or /who target still gets a useful, unquoted hint
        # if the original slash command was already deleted.
        options = {'chat_id': msg.chat_id, 'text': text}
        topic = getattr(msg, 'message_thread_id', None)
        if topic is not None:
            options['message_thread_id'] = topic
        try:
            await context.bot.send_message(**options)
        except TelegramError as exc:
            LOG.warning('Unable to send activity command notice: %s', type(exc).__name__)

    async def _xp_username(self, chat_id, username):
        # Fallback only when gc_users has not yet observed the participant.
        # XP usernames also come from real messages, scoped to this group.
        try:
            store = self.s.xp.db.db
            if store is None:
                return None
            async with store.execute(
                'SELECT user_id,name,username FROM xp_users '
                'WHERE chat_id=? AND username=? COLLATE NOCASE '
                'ORDER BY last_at DESC,user_id ASC LIMIT 1',
                (int(chat_id), username.lstrip('@'))
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            return (int(row['user_id']), str(row['name']), str(row['username']))
        except (AttributeError, KeyError, TypeError, sqlite3.Error) as exc:
            LOG.debug('XP identity lookup unavailable (%s)', type(exc).__name__)
            return None

    async def _pokemon_picture(self, url):
        # Trusted sprite repository only: avoid arbitrary user-controlled URLs.
        parsed=urlsplit(url)
        if parsed.scheme!='https' or (parsed.hostname or '').lower()!='raw.githubusercontent.com':
            raise ValueError('Untrusted Pokémon artwork endpoint')
        web=getattr(self.s,'web',None)
        if web is None:
            raise ValueError('No media downloader configured')
        async with asyncio.timeout(12):
            raw,_,status=await web.bytes(url,limit=4_000_000)
        if status!=200 or not raw or len(raw)>4_000_000:
            raise ValueError('Pokémon artwork unavailable')
        # Validate compressed image and dimensions before uploading bytes.
        await asyncio.to_thread(_be57_validate_pokemon, raw)
        image=io.BytesIO(raw)
        image.name='pokemon.png'
        return image

    async def _known_group_id(self, chat_id, user_id):
        """Resolve explicit numeric IDs only from observed members of this group."""
        if not 0<int(user_id)<10**16:
            return None
        db_path=Path(self.s.config.data_dir)/'gc'/'messages.sqlite3'
        if not db_path.is_file():return None
        def query():
            conn=sqlite3.connect(f'file:{db_path.resolve().as_posix()}?mode=ro',uri=True,timeout=3)
            try:
                row=conn.execute('SELECT user_id,name,username FROM gc_users WHERE chat_id=? AND user_id=? ORDER BY last_at DESC LIMIT 1',
                                 (int(chat_id),int(user_id))).fetchone()
                return (int(row[0]),str(row[1]),str(row[2]) if row[2] else None) if row else None
            except sqlite3.OperationalError:
                return None
            finally:conn.close()
        return await asyncio.to_thread(query)

    async def _user(self, update, context, *, command='actv'):
        msg = update.effective_message
        chat = update.effective_chat
        user = update.effective_user
        if not msg or not chat or not user:
            return None
        args = list(getattr(context, 'args', None) or [])
        # Telegram text_mention contains a trustworthy numeric Telegram user id.
        # It takes priority over the replied-to person, just like @username.
        for entity in getattr(msg,'entities',None) or []:
            if getattr(entity,'type',None)=='text_mention' and getattr(entity,'user',None):
                who=entity.user
                if not getattr(who,'is_bot',False):
                    return (who.id,who.full_name,who.username)
        if len(args)==1 and args[0].isdigit():
            selected=await self._known_group_id(chat.id,args[0])
            if selected:return selected
            await self._notice(msg,context,'Numeric user id not recorded in this group. Reply to their message.')
            return None
        # Explicit @username wins over reply, making /who @target and
        # /actv @target deterministic. Never silently select the caller when
        # an unknown username is supplied.
        if args:
            import re
            if len(args) != 1 or re.fullmatch(r'@[A-Za-z0-9_]{5,32}', args[0]) is None:
                await self._notice(msg, context,
                                   f'Use /{command} @username or reply to a member.')
                return None
            database = Path(self.s.config.data_dir) / 'gc' / 'messages.sqlite3'
            selected = await asyncio.to_thread(resolve_username, database, chat.id, args[0])
            if not selected:
                selected = await self._xp_username(chat.id, args[0])
            if not selected:
                await self._notice(msg, context,
                                   'User not found in this group. Reply to their message.')
                return None
            try:
                member = await asyncio.wait_for(context.bot.get_chat_member(chat.id, selected[0]), timeout=5)
                current = member.user
                if (member.status in ('left','kicked') or
                    (current.username or '').casefold() != args[0].lstrip('@').casefold()):
                    selected = None
                else:
                    selected = (current.id,current.full_name,current.username)
            except asyncio.CancelledError:
                raise
            except Exception:
                selected = None
            if selected is None:
                await self._notice(msg,context,'Current username could not be verified. Reply to the member’s message.')
                return None
            return selected
        if msg.reply_to_message and msg.reply_to_message.from_user:
            chosen = msg.reply_to_message.from_user
            if not chosen.is_bot:
                return (chosen.id, chosen.full_name, chosen.username)
        return (user.id, user.full_name, user.username)

    async def activity(self,update,context):
            # ACTV43_LIQUID_GLASS: preserve target selection, other commands and GC.
            from ..actv_glass_v62843.integration import activity
            return await activity(self,update,context)
            # Avoid spam on network error; no retry after uncertain send_photo state.

    async def cover_command(self,update,context):
        msg=update.effective_message;chat=update.effective_chat;user=update.effective_user
        if not msg or not chat or chat.type not in ('group','supergroup') or not user:return
        from ..xp.w_cover import W_COVER_ADMIN_ID
        if int(user.id)!=int(W_COVER_ADMIN_ID):
            await msg.reply_text('This command is reserved for the authorized administrator.')
            return
        args=getattr(context,'args',[]) or []
        current=cover_file(self.s.config.data_dir,chat.id)
        if len(args)==1 and args[0].lower()=='status':
            await msg.reply_text('Activity logo: configured.' if current.is_file() else 'Activity logo: not configured.')
            return
        if len(args)==1 and args[0].lower()=='remove':
            await asyncio.to_thread(current.unlink,missing_ok=True)
            await msg.reply_text('Activity logo removed.')
            return
        ref=getattr(msg,'reply_to_message',None)
        try:
            if ref and getattr(ref,'photo',None):
                pic=ref.photo[-1]
                if pic.file_size and pic.file_size>MAX_PHOTO:raise ValueError('Cover must be under 2 MB.')
                f=await asyncio.wait_for(context.bot.get_file(pic.file_id),timeout=8)
                data=bytes(await asyncio.wait_for(f.download_as_bytearray(),timeout=12))
            elif len(args)==1 and args[0].startswith('https://'):
                # Reuse the project's public-address validation; never fetch arbitrary hosts.
                from ..xp.xp_cover_manager import verify_cover
                safe=await verify_cover(self.s,args[0])
                data,_,status=await self.s.web.bytes(safe,limit=MAX_PHOTO)
                if status!=200:raise ValueError('Cover URL unavailable.')
            else:
                await msg.reply_text('Reply to a photo with /acover, or use /acover <public image URL>. /acover remove · /acover status')
                return
            image=await asyncio.to_thread(encode_cover,data)
            await asyncio.to_thread(atomic_write,current,image)
            await msg.reply_text('Activity logo configured for this group.')
        except (ValueError,TelegramError,asyncio.TimeoutError,OSError) as exc:
            LOG.warning('Activity cover rejected: %s',type(exc).__name__)
            await msg.reply_text('Unable to save the activity logo. Use a public PNG, JPEG or WEBP under 2 MB.')

    async def _json(self,url):
        # Hardcoded providers only. Reuse MediaGuard's SSRF-guarded keepalive pool
        # instead of creating a fresh TLS session on every command.
        web=getattr(self.s,'web',None)
        if web is not None:
            async with asyncio.timeout(9):
                raw,_,status=await web.bytes(url,limit=250_000)
            if status!=200:raise ValueError('Provider unavailable')
            return json.loads(raw)
        # Fallback for independently mounted command tests.
        async with httpx.AsyncClient(timeout=httpx.Timeout(8,connect=4),follow_redirects=False,
                                      headers={'User-Agent':'MediaGuard/6.26.5 (Telegram game commands)'}) as client:
            r=await client.get(url)
            r.raise_for_status()
            if len(r.content)>250_000:raise ValueError('API response is too large')
            return r.json()

    async def pokemon(self,update,context):
        """Resilient Pokémon draw: local identification when remote metadata is down.

        Trainer always refers to resolved command target. No fake base stats.
        """
        msg=update.effective_message;chat=update.effective_chat;user=update.effective_user
        if not msg or not chat or not user:return
        if not self._cooldown(('who',chat.id),4):return
        target=await self._user(update,context,command='who')
        if target is None:return
        target_id,target_name,_=target
        seen=self.pokemon_history[chat.id]
        ident,tier,chance=choose_pokemon()
        for _ in range(8):
            if ident not in seen:break
            ident,tier,chance=choose_pokemon()
        seen.append(ident)
        # Selected fallback labels are species names, not invented statistics.
        local_names={1:'Bulbasaur',2:'Ivysaur',3:'Venusaur',4:'Charmander',5:'Charmeleon',6:'Charizard',
            7:'Squirtle',8:'Wartortle',9:'Blastoise',10:'Caterpie',13:'Weedle',16:'Pidgey',17:'Pidgeotto',
            19:'Rattata',20:'Raticate',21:'Spearow',22:'Fearow',23:'Ekans',25:'Pikachu',26:'Raichu',
            29:'Nidoran F',32:'Nidoran M',35:'Clefairy',36:'Clefable',37:'Vulpix',38:'Ninetales',
            39:'Jigglypuff',40:'Wigglytuff',41:'Zubat',43:'Oddish',44:'Gloom',45:'Vileplume',
            46:'Paras',47:'Parasect',48:'Venonat',52:'Meowth',53:'Persian',54:'Psyduck',
            56:'Mankey',58:'Growlithe',59:'Arcanine',60:'Poliwag',63:'Abra',65:'Alakazam',
            66:'Machop',68:'Machamp',69:'Bellsprout',71:'Victreebel',72:'Tentacool',
            74:'Geodude',76:'Golem',77:'Ponyta',79:'Slowpoke',80:'Slowbro',81:'Magnemite',
            84:'Doduo',85:'Dodrio',86:'Seel',88:'Grimer',89:'Muk',90:'Shellder',92:'Gastly',
            93:'Haunter',94:'Gengar',95:'Onix',96:'Drowzee',97:'Hypno',98:'Krabby',
            99:'Kingler',100:'Voltorb',102:'Exeggcute',103:'Exeggutor',104:'Cubone',
            105:'Marowak',106:'Hitmonlee',107:'Hitmonchan',108:'Lickitung',109:'Koffing',
            110:'Weezing',111:'Rhyhorn',112:'Rhydon',113:'Chansey',115:'Kangaskhan',
            117:'Seadra',118:'Goldeen',120:'Staryu',122:'Mr. Mime',123:'Scyther',124:'Jynx',
            125:'Electabuzz',126:'Magmar',127:'Pinsir',129:'Magikarp',130:'Gyarados',
            131:'Lapras',132:'Ditto',133:'Eevee',134:'Vaporeon',135:'Jolteon',136:'Flareon',
            137:'Porygon',141:'Kabutops',142:'Aerodactyl',143:'Snorlax',144:'Articuno',
            145:'Zapdos',146:'Moltres',147:'Dratini',148:'Dragonair',149:'Dragonite',
            150:'Mewtwo',151:'Mew',152:'Chikorita',155:'Cyndaquil',158:'Totodile',
            243:'Raikou',244:'Entei',245:'Suicune',249:'Lugia',250:'Ho-Oh',251:'Celebi',
            377:'Regirock',378:'Regice',379:'Registeel',380:'Latias',381:'Latios',
            382:'Kyogre',383:'Groudon',384:'Rayquaza',385:'Jirachi',386:'Deoxys'}
        name=local_names.get(ident,f'Pokémon #{ident}')
        power=None
        picture_url=f'https://raw.githubusercontent.com/PokeAPI/sprites/master/sprites/pokemon/other/official-artwork/{ident}.png'
        cache=getattr(self,'_who_cache',None)
        if cache is None:cache={};self._who_cache=cache
        cached=cache.get(ident)
        if cached and cached[0]>time.monotonic():
            name,power,picture_url=cached[1:]
        else:
            data=None
            try:
                data=await asyncio.wait_for(self._json(f'https://pokeapi.co/api/v2/pokemon/{ident}'),timeout=10)
            except Exception as exc:
                # Use the external client's own direct HTTPS request if the
                # project web pool/proxy is unhealthy; never fetch arbitrary URLs.
                LOG.info('Pokémon primary data unavailable (%s)',type(exc).__name__)
                try:
                    async with httpx.AsyncClient(timeout=httpx.Timeout(8,connect=4),follow_redirects=False) as client:
                        response=await client.get(f'https://pokeapi.co/api/v2/pokemon/{ident}')
                        response.raise_for_status()
                        if len(response.content)<=250_000:data=response.json()
                except (httpx.HTTPError,ValueError,asyncio.TimeoutError) as fallback_exc:
                    LOG.info('Pokémon metadata fallback unavailable (%s)',type(fallback_exc).__name__)
            if isinstance(data,dict):
                original=str(data.get('name') or '').replace('-',' ').strip()
                if original:name=original.title()[:70]
                stats=data.get('stats')
                if isinstance(stats,list) and stats:
                    try:power=sum(int(entry['base_stat']) for entry in stats)
                    except (TypeError,ValueError,KeyError):power=None
                actual=((data.get('sprites') or {}).get('other') or {}).get('official-artwork') or {}
                candidate=actual.get('front_default') or (data.get('sprites') or {}).get('front_default')
                parsed=urlsplit(str(candidate))
                if parsed.scheme=='https' and parsed.hostname=='raw.githubusercontent.com' and parsed.path.startswith('/PokeAPI/sprites/'):
                    picture_url=str(candidate)
                if len(cache)>250:cache.clear()
                cache[ident]=(time.monotonic()+7200,name,power,picture_url)
        # The actual Pokémon picture and its lowercase specification caption
        # belong to the Telegraph page, not a separate Telegram photo.
        from .telegraph_who import create_who_page
        cooldown=getattr(self,'_who_telegraph_fail_until',0)
        if time.monotonic()>=cooldown:
            try:
                link=await create_who_page(
                    self.s.config.data_dir,ident=ident,name=name,artwork=picture_url,
                    power=power,tier=tier,chance=chance,trainer=target_name)
            except asyncio.CancelledError:
                raise
            except (httpx.HTTPError,ValueError,RuntimeError,OSError,asyncio.TimeoutError) as exc:
                LOG.warning('Telegraph publication unavailable (%s)',type(exc).__name__)
                self._who_telegraph_fail_until=time.monotonic()+90
            else:
                # MG_WHO_EXPANSIVE_6270: expand Telegraph artwork above a clean caption.
                from .who_preview_v6270 import send_who_page
                try:
                    await send_who_page(
                        context.bot, chat_id=chat.id,
                        thread_id=getattr(msg, 'message_thread_id', None),
                        link=link, ident=ident, name=name, power=power,
                        tier=tier, chance=chance,
                        target_id=target_id, target_name=target_name)
                except (TelegramError,asyncio.TimeoutError) as exc:
                    LOG.warning('Telegraph preview delivery uncertain (%s)',type(exc).__name__)
                return
        # Preserve basic /who functionality if Telegraph is temporarily down.
        # This fallback is explicit in logs; never fabricate Pokémon base stats.
        caption=(f'{name.lower()} · #{ident}\n'
                 + (f'power: {power} base stats\n' if power is not None else '')
                 + f'rarity: {tier.lower()}\n'
                 + f'draw chance: {chance}% · game tier\n'
                 + f'trainer: {target_name.lower()}')
        try:
            await self._send_image(msg,context,photo=picture_url,caption=caption,
                                   connect_timeout=8,read_timeout=30,write_timeout=30)
        except BadRequest as exc:
            if self._remote_photo_rejected(exc):
                try:
                    raw=await self._pokemon_picture(picture_url)
                    await self._send_image(msg,context,photo=raw,caption=caption,
                                           connect_timeout=8,read_timeout=30,write_timeout=30)
                except (TelegramError,asyncio.TimeoutError,ValueError,OSError) as inner:
                    LOG.warning('Pokémon fallback unavailable (%s)',type(inner).__name__)
            else:
                LOG.warning('Pokémon fallback rejected (%s)',type(exc).__name__)
        except (TelegramError,asyncio.TimeoutError) as exc:
            LOG.warning('Pokémon fallback upload uncertain (%s)',type(exc).__name__)

    async def cat(self,update,context):
        msg=update.effective_message;chat=update.effective_chat
        if not msg or not chat:return
        if not self._cooldown(('meow',chat.id),4):return
        url=None
        try:
            async with self._cat_lock:
                for _ in range(2):
                    results=await self._json('https://api.thecatapi.com/v1/images/search?limit=1')
                    if not isinstance(results,list) or not results:continue
                    candidate=str(results[0].get('url',''))
                    host=(urlsplit(candidate).hostname or '').lower()
                    if urlsplit(candidate).scheme!='https' or not (host=='thecatapi.com' or host.endswith('.thecatapi.com')):
                        continue
                    if candidate not in self.cat_history[chat.id]:
                        url=candidate;self.cat_history[chat.id].append(candidate)
                        break
        except (httpx.HTTPError,ValueError,KeyError,asyncio.TimeoutError) as exc:
            LOG.info('Cat API unreachable, using public image endpoint: %s',type(exc).__name__)
        if not url:
            # Hardcoded provider, public animal imagery. No user-submitted URLs.
            url=f'https://cataas.com/cat?mg={random.SystemRandom().randrange(1,2**31)}'
        try:
            await self._send_image(msg,context,photo=url,connect_timeout=8,read_timeout=30,write_timeout=30)
        except (TelegramError,asyncio.TimeoutError) as exc:
            # No duplicate after ambiguous upload timeout.
            LOG.warning('Cat image send unavailable: %s',type(exc).__name__)


def install_activity_v6265(app,service):
    ext=ActivityCommands(service)
    ext.install(app)
    from .perf import instrument
    instrument(service)
    service.activity_v6265=ext
    return ext


def _be57_validate_pokemon(raw):
    from PIL import Image
    with Image.open(io.BytesIO(raw)) as pic:
        if pic.format not in ('PNG','JPEG','WEBP') or pic.width*pic.height>10_000_000:
            raise ValueError('Unsupported Pokémon artwork')
        pic.verify()
