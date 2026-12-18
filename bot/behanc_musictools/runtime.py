"""Public /find and /tap commands, bounded requests and deleted-command-safe delivery."""
from __future__ import annotations

import os
import asyncio
from collections import OrderedDict
from html import escape
from io import BytesIO
import logging
from pathlib import Path
import re
import time

import httpx
from telegram import ReplyParameters, LinkPreviewOptions
from telegram.error import BadRequest
from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler, filters

from .zone import ZoneFailure, secret, youtube_url, recognize, random_tap, short_audio, download, trusted_url, MAX_INPUT
from .telegraph import TelegraphCards
from .full_audio import full_source_audio, FullMediaUnavailable

LOG=logging.getLogger('behanc.musictools')
BARE=re.compile(r'^\s*(find|tap)(?:@[A-Za-z0-9_]{5,32})?(?:\s+\S.*)?$',re.I)
HANDLE=re.compile(r'^@[A-Za-z0-9_]{5,32}$')
TTL=1800
MAX_TRACKED=4096


def _deleted(exc):
    return isinstance(exc,BadRequest) and any(x in str(exc).lower() for x in
        ('message to be replied not found','replied message not found','reply message not found','message to reply not found'))


class RecentMessages:
    """Only references and handles. Never stores message content."""
    def __init__(self):
        self.users=OrderedDict()
        self.ids=OrderedDict()

    async def record(self,update,context):
        msg=update.effective_message
        user=update.effective_user
        if not msg or not user or user.is_bot or not getattr(msg,'chat_id',None):
            return
        if getattr(msg,'sender_chat',None) is not None:
            return
        if str(getattr(msg,'text',None) or '').lstrip().startswith('/'):
            return
        now=time.monotonic()
        key=(msg.chat_id,(user.username or '').casefold(),getattr(msg,'message_thread_id',None))
        if key[1]:
            self.users.pop(key,None)
            self.users[key]=(msg.message_id,user.id,now)
        ident=(msg.chat_id,user.id,getattr(msg,'message_thread_id',None))
        self.ids.pop(ident,None)
        self.ids[ident]=(msg.message_id,now)
        while self.users and (len(self.users)>MAX_TRACKED or now-next(iter(self.users.values()))[2]>TTL):
            self.users.popitem(last=False)
        while self.ids and (len(self.ids)>MAX_TRACKED or now-next(iter(self.ids.values()))[1]>TTL):
            self.ids.popitem(last=False)

    def latest_id(self,chat_id,user_id,thread_id):
        result=self.ids.get((chat_id,user_id,thread_id))
        if result and time.monotonic()-result[1]<TTL:
            return result[0]
        return None

    def latest(self,chat_id,handle,thread_id):
        key=(chat_id,(handle or '').lstrip('@').casefold(),thread_id)
        result=self.users.get(key)
        if result and time.monotonic()-result[2]<TTL:
            return result[0]
        return None


class Runtime:
    def __init__(self,app,service):
        self.app=app
        self.service=service
        self.recent=RecentMessages()
        self.telegraph=TelegraphCards(Path(service.config.data_dir))
        # Provider success is variable; cap concurrent Shazam POSTs to one.
        self.find_slots=asyncio.Semaphore(1)
        self.tap_slots=asyncio.Semaphore(2)
        self.work=set()
        self.seen=OrderedDict()
        self.last_used={}
        self.installed=False

    async def allowed(self,update):
        chat=update.effective_chat
        if not chat or chat.type not in ('private','group','supergroup'):
            return False
        if chat.type=='private':
            return True
        mg=getattr(self.service,'multigroup',None)
        method=getattr(mg,'is_allowed',None)
        if callable(method):
            result=method(chat.id)
            if asyncio.iscoroutine(result):
                result=await result
            return bool(result)
        primary=getattr(getattr(getattr(self.service,'voice',None),'cfg',None),'chat_id',None)
        if chat.id==primary:
            return True
        return False

    def _admit(self,msg,cmd,cooldown):
        if not msg or not msg.from_user or msg.from_user.is_bot:
            return False
        now=time.monotonic()
        token=(msg.chat_id,msg.message_id,cmd)
        if token in self.seen:
            return False
        self.seen[token]=now
        while self.seen and (len(self.seen)>2000 or now-next(iter(self.seen.values()))>600):
            self.seen.popitem(last=False)
        actor=(msg.chat_id,msg.from_user.id,cmd)
        if now-self.last_used.get(actor,0)<cooldown:
            return False
        self.last_used[actor]=now
        return True

    def _spawn(self,coro,name):
        task=asyncio.create_task(coro,name=name)
        self.work.add(task)
        task.add_done_callback(self.work.discard)

    async def find(self,update,context):
        msg=update.effective_message
        if msg and await self.allowed(update) and self._admit(msg,'find',6):
            if len(self.work)<8:
                self._spawn(self._find(msg,context),'behanc_find')
        raise ApplicationHandlerStop

    async def tap(self,update,context):
        msg=update.effective_message
        if msg and await self.allowed(update) and self._admit(msg,'tap',5):
            if len(self.work)<8:
                self._spawn(self._tap(msg,context),'behanc_tap')
        raise ApplicationHandlerStop

    async def bare(self,update,context):
        if os.getenv('BEHANC_PLAIN_COMMANDS','0').strip().lower() not in ('1','true','on'):
            return
        msg=update.effective_message
        text=getattr(msg,'text','') if msg else ''
        found=BARE.match(text or '')
        if found:
            cmd=found.group(1).lower()
            if cmd=='find':await self.find(update,context)
            else:await self.tap(update,context)
            raise ApplicationHandlerStop

    @staticmethod
    def _source(msg):
        src=getattr(msg,'reply_to_message',None)
        if not src:
            return None,None
        for field in ('audio','voice','video','video_note','document'):
            media=getattr(src,field,None)
            if media is not None:
                mime=str(getattr(media,'mime_type','') or '')
                if field=='document' and not (mime.startswith('audio/') or mime.startswith('video/')):
                    return None,None
                return media, ('mp4' if field in ('video','video_note') or mime.startswith('video/') else 'ogg' if field=='voice' else 'mp3' if mime=='audio/mpeg' else 'm4a')
        return None,None

    async def _send(self,method,msg,*,target=None,**kwargs):
        fields={'chat_id':msg.chat_id,**kwargs}
        thread=getattr(msg,'message_thread_id',None)
        if thread is not None:
            fields['message_thread_id']=thread
        if target is not None:
            fields['reply_parameters']=ReplyParameters(message_id=int(target),allow_sending_without_reply=False)
        for key in ('photo','audio','animation','video'):
            obj=fields.get(key)
            if callable(getattr(obj,'seek',None)):obj.seek(0)
        action=getattr(self.app.bot,method)
        try:
            return await action(**fields)
        except BadRequest as exc:
            if target is None or not _deleted(exc):
                raise
            fields.pop('reply_parameters',None)
            for key in ('photo','audio','animation','video'):
                obj=fields.get(key)
                if callable(getattr(obj,'seek',None)):obj.seek(0)
            return await action(**fields)

    def _args(self,msg):
        text=str(getattr(msg,'text','') or '')
        return re.sub(r'^\s*/?(find|tap)(?:@[A-Za-z0-9_]{5,32})?\s*','',text,flags=re.I).strip()

    async def _find(self,msg,context):
        status=None
        try:
            text=self._args(msg)
            media,ext=self._source(msg)
            url=youtube_url(text) if text else None
            if not media and not url:
                await self._send('send_message',msg,text='Reply to a video/audio or use /find with a YouTube URL.')
                return
            # Command may have already been deleted: do not attach progress to it.
            try:
                status=await self._send('send_message',msg,text='Identifying music…')
            except Exception:
                status=None
            async with self.find_slots:
                key=secret(Path(self.service.config.data_dir))
                audio=None; sample=None; raw=None; name='clip.m4a'
                if media:
                    if getattr(media,'file_size',0) and media.file_size>MAX_INPUT:
                        raise ZoneFailure('This media exceeds the Bot API 20 MB download limit', code='bad_input')
                    # The old outer 12s timeout cancelled getFile even though
                    # Telegram sometimes completed the idempotent lookup at 15s.
                    lookup_started=time.monotonic()
                    try:
                        file=await asyncio.wait_for(self.app.bot.get_file(
                            media.file_id,connect_timeout=10,read_timeout=28,
                            pool_timeout=12,write_timeout=12),timeout=38)
                    except asyncio.TimeoutError:
                        LOG.warning('find get_file timeout chat=%s request=%s elapsed_ms=%s',
                            msg.chat_id,msg.message_id,round((time.monotonic()-lookup_started)*1000))
                        raise ZoneFailure('Telegram file lookup timed out. Please retry.', code='telegram_timeout') from None
                    except Exception as exc:
                        LOG.warning('find get_file failed type=%s',type(exc).__name__)
                        raise ZoneFailure('Telegram could not locate the submitted file. Please retry.',code='telegram_network') from None
                    LOG.info('find get_file ready request=%s elapsed_ms=%s',
                        msg.message_id,round((time.monotonic()-lookup_started)*1000))
                    try:
                        raw=bytes(await asyncio.wait_for(file.download_as_bytearray(),timeout=52))
                    except asyncio.TimeoutError:
                        raise ZoneFailure('Telegram media download timed out. Please retry.', code='telegram_timeout') from None
                    except Exception as exc:
                        LOG.warning('find media download failed type=%s',type(exc).__name__)
                        raise ZoneFailure('Telegram could not download the submitted media.',code='telegram_network') from None
                    if len(raw)>MAX_INPUT:
                        raise ZoneFailure('Media exceeds 20 MB', code='bad_input')
                    try:
                        sample,name=await short_audio(raw,ext,format='mp3')
                    except ZoneFailure as transcode_error:
                        if transcode_error.code != 'local_conversion':
                            raise
                        # Some PRoot FFmpeg builds omit libmp3lame. PCM WAV
                        # provides a standard local fallback before any POST.
                        LOG.info('find local_mp3_unavailable fallback=wav request=%s',msg.message_id)
                        sample,name=await short_audio(raw,ext,format='wav')
                    audio=sample
                # A definitive *no_match* on the initial 10 seconds may simply
                # mean an intro without music. Try one later excerpt if the
                # Telegram metadata confirms that the source is long enough.
                # Provider outages, 403, 429 and uncertain transport failures
                # NEVER trigger additional billed recognition requests.
                try:
                    result=await recognize(key=key,audio=audio,filename=name,url=url)
                except ZoneFailure as exc:
                    # A definitive provider *conversion* failure can justify
                    # exactly ONE different local encoding, never an HTTP
                    # timeout, 429, 403, 503, or generic upstream 500.
                    if exc.code == 'conversion' and raw is not None and media is not None:
                        LOG.info('find provider_conversion fallback=wav request=%s',msg.message_id)
                        alternative, alternative_name = await short_audio(raw,ext,format='wav')
                        result=await recognize(key=key,audio=alternative,filename=alternative_name)
                        sample,name=alternative,alternative_name
                    elif exc.code != 'no_match' or raw is None or media is None:
                        raise
                    else:
                        result=None
                    if result is not None:
                        pass
                    else:
                        seconds=getattr(media,'duration',None)
                        if seconds is None:
                            seconds=getattr(getattr(msg,'reply_to_message',None),'video',None)
                            seconds=getattr(seconds,'duration',None)
                        try:
                            seconds=int(seconds)
                        except (TypeError,ValueError,OverflowError):
                            seconds=0
                        if seconds < 25:
                            raise
                        # 18 seconds avoids a music-free opening while leaving
                        # enough room for a 10-second sample in a 30-second video.
                        seek=min(30,max(12,(seconds-10)//2))
                        try:
                            try:
                                later,later_name=await short_audio(raw,ext,start_seconds=seek,format='mp3')
                            except ZoneFailure as conversion_error:
                                if conversion_error.code != 'local_conversion':
                                    raise
                                later,later_name=await short_audio(raw,ext,start_seconds=seek,format='wav')
                        except ZoneFailure as conv:
                            LOG.info('find later excerpt unavailable code=%s',conv.code)
                            raise exc
                        LOG.info('find retry after confirmed_no_match offset=%ss',seek)
                        try:
                            result=await recognize(key=key,audio=later,filename=later_name)
                            # The submitted media excerpt is used as audio fallback
                            # only if the second recognition actually succeeded.
                            sample,name=later,later_name
                        except ZoneFailure as second:
                            LOG.info('find later excerpt failed code=%s',second.code)
                            raise
                LOG.info('find recognized title_len=%d artist_len=%d',
                         len(result['title']),len(result['artist']))
                # Identification and delivery are separate concerns. Shazam only
                # listens to a short excerpt; never send that ten-second sample
                # as the identified full-length song.
                target=getattr(getattr(msg,'reply_to_message',None),'message_id',None)
                card_task=asyncio.create_task(self.telegraph.create(result),name='behanc_find_telegraph')
                full_task=(asyncio.create_task(full_source_audio(raw,ext),
                    name='behanc_find_full_source') if raw is not None else None)
                try:
                    try:
                        page=await asyncio.wait_for(card_task,timeout=20)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        LOG.info('find telegraph unavailable type=%s',type(exc).__name__)
                        page=None
                    cover=None
                    if not page and result.get('cover'):
                        try:
                            async with httpx.AsyncClient(trust_env=False,follow_redirects=False,
                                timeout=httpx.Timeout(connect=6,read=12,write=6,pool=3)) as client:
                                cover,_=await download(client,result['cover'],cap=5_000_000,cover=True)
                        except ZoneFailure:
                            pass
                    if page:
                        # Bot API's explicit link preview URL lets the visible
                        # message contain only one invisible separator. No raw
                        # Telegraph address, no duplicate title/artist block.
                        opts=LinkPreviewOptions(url=page,prefer_large_media=True,
                                                show_above_text=True)
                        try:
                            sent=await self._send('send_message',msg,target=target,
                                text='\u2063', link_preview_options=opts)
                        except BadRequest as exc:
                            # Certain Telegram clients reject nonprinting-only
                            # messages; show a minimal masked hyperlink instead.
                            if 'empty' not in str(exc).lower() and 'entities' not in str(exc).lower():
                                raise
                            sent=await self._send('send_message',msg,target=target,
                                text='<a href="'+escape(page,quote=True)+'">♫</a>',
                                parse_mode='HTML',link_preview_options=opts)
                    elif cover:
                        cover_io=BytesIO(cover);cover_io.name='BEHANC_cover.jpg'
                        sent=await self._send('send_photo',msg,target=target,photo=cover_io)
                    else:
                        sent=await self._send('send_message',msg,target=target,
                            text=result['title']+' · '+result['artist'])

                    # This is the entire audio *of the supplied media* if the
                    # file contains >=45 seconds. The Shazam preview and 10s
                    # identification excerpt are never sent. URL-only matches
                    # cannot invent an unavailable full-length recording.
                    if full_task is not None:
                        try:
                            full_audio,source_seconds=await asyncio.wait_for(full_task,timeout=75)
                            sound=BytesIO(full_audio);sound.name='BEHANC_full_source.mp3'
                            await self._send('send_audio',msg,target=sent.message_id,
                                audio=sound,title=result['title'][:64],
                                performer=result['artist'][:64],
                                duration=source_seconds,
                                read_timeout=35,write_timeout=65)
                            LOG.info('find source audio delivered duration_s=%s',source_seconds)
                        except (FullMediaUnavailable,asyncio.TimeoutError) as exc:
                            LOG.info('find full source unavailable reason=%s',str(exc)[:70])
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            LOG.warning('find full source delivery error type=%s',type(exc).__name__)
                    LOG.info('find delivered chat=%s request=%s telegraph=%s',
                             msg.chat_id,msg.message_id,bool(page))
                finally:
                    if not card_task.done():
                        card_task.cancel()
                        await asyncio.gather(card_task,return_exceptions=True)
                    if full_task is not None and not full_task.done():
                        full_task.cancel()
                        await asyncio.gather(full_task,return_exceptions=True)

        except asyncio.CancelledError:raise
        except ZoneFailure as exc:
            code=getattr(exc,'code','unknown')
            status_code=getattr(exc,'http_status',None)
            LOG.warning('find failed category=%s http=%s chat=%s request=%s',
                        code,status_code,msg.chat_id,msg.message_id)
            # Distinct, stable messages. The provider's raw `msg` is not echoed
            # because it may include a key, internal URL, or stack trace.
            user_text = (str(exc)[:175] if code != 'unknown'
                         else 'Music identification failed. Try another clip.')
            try:await self._send('send_message',msg,text=user_text)
            except Exception:pass
        except Exception as exc:
            LOG.exception('find error type=%s',type(exc).__name__)
            try:await self._send('send_message',msg,text='Music identification encountered an internal error.')
            except Exception:pass
        finally:
            if status is not None:
                try:await self.app.bot.delete_message(msg.chat_id,status.message_id)
                except Exception:pass

    async def _tap(self,msg,context):
        try:
            args=self._args(msg)
            direct=getattr(msg,'reply_to_message',None)
            target=getattr(direct,'message_id',None)
            if target is None and HANDLE.fullmatch(args):
                target=self.recent.latest(msg.chat_id,args,getattr(msg,'message_thread_id',None))
            if target is None:
                # Telegram text-mention entities can identify users who have
                # no public @username. Never guess a user from a display name.
                for ent in getattr(msg,'entities',None) or ():
                    if getattr(ent,'type',None)=='text_mention':
                        mentioned=getattr(ent,'user',None)
                        uid=getattr(mentioned,'id',None)
                        if isinstance(uid,int) and uid>0:
                            target=self.recent.latest_id(msg.chat_id,uid,getattr(msg,'message_thread_id',None))
                            if target is not None: break
            async with self.tap_slots:
                content,typ=await random_tap()
            # CDN sometimes reports application/octet-stream. Verify magic,
            # don't trust the MIME header alone. Telegram photos reject WEBP.
            if content.startswith((b'GIF87a',b'GIF89a')):
                typ='image/gif'
            elif len(content)>12 and content[4:8]==b'ftyp':
                typ='video/mp4'
            elif content.startswith(b'\xff\xd8\xff'):
                typ='image/jpeg'
            elif content.startswith(b'\x89PNG\r\n\x1a\n'):
                typ='image/png'
            elif content.startswith(b'RIFF') and content[8:12]==b'WEBP':
                typ='image/webp'
            else:
                raise ZoneFailure('Unrecognized tap media format')
            if typ=='image/webp':
                from PIL import Image, ImageOps
                with Image.open(BytesIO(content)) as inp:
                    if inp.width*inp.height>18_000_000:
                        raise ZoneFailure('Tap image exceeds pixel limit')
                    out=BytesIO()
                    ImageOps.exif_transpose(inp).convert('RGB').save(out,'JPEG',quality=88)
                    content=out.getvalue()
                typ='image/jpeg'
            ext='gif' if typ=='image/gif' else 'mp4' if typ=='video/mp4' else 'jpg' if typ=='image/jpeg' else 'png'
            media=BytesIO(content)
            media.name='BEHANC_tap.'+ext
            method='send_animation' if typ in ('image/gif','video/mp4') else 'send_photo'
            field='animation' if method=='send_animation' else 'photo'
            await self._send(method,msg,target=target,**{field:media},read_timeout=30,write_timeout=55)
            LOG.info('tap delivered chat=%s request=%s kind=%s',msg.chat_id,msg.message_id,typ)
        except asyncio.CancelledError:raise
        except ZoneFailure as exc:
            LOG.warning('tap failed kind=%s',str(exc)[:80])
            try:await self._send('send_message',msg,text='Tap unavailable. Try again later.')
            except Exception:pass
        except Exception as exc:
            LOG.exception('tap failed type=%s',type(exc).__name__)


def install(app,service):
    existing=getattr(service,'behanc_musictools',None)
    if existing is not None:return existing
    r=Runtime(app,service)
    # Record early enough for aliases/reply discovery; original privacy mode
    # still limits the messages the Telegram Bot API delivers to the bot.
    app.add_handler(MessageHandler(filters.ALL,r.recent.record,block=True),group=-1_110_000)
    app.add_handler(CommandHandler('find',r.find),group=-1_109_999)
    app.add_handler(CommandHandler('tap',r.tap),group=-1_109_999)
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(BARE),r.bare),group=-1_109_998)
    service.behanc_musictools=r
    r.installed=True
    LOG.info('find/tap registered groups=-1110000,-1109999,-1109998')
    return r
