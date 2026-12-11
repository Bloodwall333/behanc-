"""Local MP3 extraction with bounded CPU, exact-reply metadata workflow and group staff controls."""
from __future__ import annotations
import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass, field
import logging
from html.parser import HTMLParser
from urllib.parse import urlsplit
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Optional

from telegram import ForceReply
from telegram.ext import (ApplicationHandlerStop, CommandHandler, MessageHandler, filters)

LOG = logging.getLogger('behanc.str29')
SOURCE_LIMIT = 20 * 1024 * 1024  # Telegram Bot API cloud download limit
OUTPUT_LIMIT = 49 * 1024 * 1024  # Telegram Bot API cloud upload headroom
MAX_DURATION = 30 * 60          # 192 kb/s MP3 ~ 44 MB
MAX_NAME = 100
W_IDLE = 30 * 60
CLEAN_AGE = 2 * 86400
MAX_GLOBAL_JOBS = 3
MEDIA_EXTS = {'.mp3','.mp4','.mpg','.mpeg','.mov','.mkv','.webm','.ogg','.opus',
              '.wav','.flac','.aac','.m4a','.3gp','.avi','.wma','.amr','.m4v'}
MAX_COVER_BYTES = 6 * 1024 * 1024
IMG_ALLOWED = frozenset({'i.ibb.co', 'ibb.co', 'imgbb.com', 'www.imgbb.com'})
COVER_SKIP = frozenset({'pular', 'skip', 'sem capa', 'nenhuma', 'none'})
ADMIN_LIST = ('rights','access','warnings','warn','unwarn','pin','unpin','skip','remove','strstatus','strcancel')


def valid_tag(value: str) -> bool:
    return (isinstance(value,str) and 1 <= len(value.strip()) <= MAX_NAME and
            not any(ord(ch)<32 or ord(ch)==127 for ch in value))


def safe_filename(artist: str, title: str) -> str:
    """No path traversal, control chars or shell interpolation in filename."""
    name = f'{artist} - {title}'
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', '_', name).strip(' .')[:135]
    return (name or 'Track') + '.mp3'


def progress_pct(seconds: float, duration: float) -> int:
    if duration <= 0:
        return 35
    return min(94,max(15,round(15+78*max(0,seconds)/duration)))


def readable_bare(text: str, *, reply: bool = False, entities=()) -> bool:
    """Only explicit command-shaped bare input; avoid accidental conversational triggers.

    Slash commands are never inspected here. Other barless commands keep their
    preexisting parsing, except suspicious strings with arbitrary mentions.
    """
    if not isinstance(text,str) or not text.strip() or text.startswith('/') or '\n' in text:
        return False
    pieces=text.split(None,1)
    cmd=pieces[0]
    if not re.fullmatch(r'[a-z0-9_]{1,32}',cmd):return False
    tail=pieces[1].strip() if len(pieces)>1 else ''
    if cmd=='str':return reply and not tail
    if cmd in ('v','q') and not reply and not tail:return False
    # A person merely mentioned in a flood message does not constitute a valid
    # playable track. For other commands, retain existing argument semantics.
    if cmd in ('play','screen') and tail.startswith('@') and '://' not in tail:
        return False
    return True


def can_be_media(msg):
    for attr in ('video','audio','voice','video_note'):
        media=getattr(msg,attr,None)
        if media and getattr(media,'file_id',None):return media
    doc=getattr(msg,'document',None)
    if doc and getattr(doc,'file_id',None):
        mime=str(getattr(doc,'mime_type','') or '')
        suffix=Path(str(getattr(doc,'file_name','') or '')).suffix.lower()
        if mime.startswith(('video/','audio/')) or suffix in MEDIA_EXTS:return doc
    return None



def _cover_url(url: str) -> tuple[str,str]:
    """Accept only HTTPS ImgBB direct images or its public image landing pages."""
    from urllib.parse import unquote
    if not isinstance(url,str) or len(url)>600 or any(ord(c)<33 for c in url):
        raise ValueError('Link inválido')
    u=urlsplit(url)
    if (u.scheme!='https' or u.hostname not in IMG_ALLOWED or u.port or
        u.username or u.password or u.query or u.fragment):
        raise ValueError('Use um link HTTPS direto do ImgBB')
    path=unquote(u.path)
    if (not path.startswith('/') or '..' in path or '\\' in path or
        '%' in path or len(path)>400):
        raise ValueError('Caminho de capa inválido')
    if u.hostname!='i.ibb.co':
        if not re.fullmatch(r'/[A-Za-z0-9_-]{3,80}/?',path):
            raise ValueError('Página ImgBB inválida')
        return 'page',url
    if (not re.fullmatch(r'/[A-Za-z0-9_-]{3,100}/[A-Za-z0-9_.-]{1,180}\.(?:jpg|jpeg|png|webp)',path,re.I)):
        raise ValueError('Imagem ImgBB inválida')
    return 'image',url


class _ImgBBMeta(HTMLParser):
    def __init__(self):
        super().__init__();self.matches=[]
    def handle_starttag(self,tag,attrs):
        if tag!='meta':return
        a=dict(attrs)
        if (a.get('property')=='og:image' or a.get('name')=='twitter:image'):
            self.matches.append(a.get('content',''))


def _jpeg_magic(data:bytes)->bool:
    return len(data)>50 and data.startswith(b'\xff\xd8\xff')


def _image_magic(data:bytes)->bool:
    return (_jpeg_magic(data) or data.startswith(b'\x89PNG\r\n\x1a\n') or
            (len(data)>12 and data[:4]==b'RIFF' and data[8:12]==b'WEBP'))


def cover_media(msg):
    """Only actual JPEG images from the Telegram message or replied photo."""
    if not msg:return None
    sizes=getattr(msg,'photo',None)
    if sizes:return sizes[-1]
    doc=getattr(msg,'document',None)
    if doc and (str(getattr(doc,'mime_type','')).lower() in ('image/jpeg','image/jpg') or
                Path(str(getattr(doc,'file_name','') or '')).suffix.lower() in ('.jpeg','.jpg')):
        return doc
    return None


@dataclass
class Job:
    chat: int
    user: int
    source_id: str
    request_id: int
    status_id: int
    directory: Path
    thread_id: int | None=None
    stage: str='download'
    artist: str=''
    title: str=''
    cover_jpeg: Optional[Path]=None
    cover_thumb: Optional[Path]=None
    cover_lock: asyncio.Lock=field(default_factory=asyncio.Lock)
    prompt_id: int=0
    tmp_mp3: Optional[Path]=None
    started: float=field(default_factory=time.monotonic)
    pct: int=0
    last_edit: float=0.
    task: Optional[asyncio.Task]=None
    expiry_task: Optional[asyncio.Task]=None
    process: object=None
    cancelled: bool=False


class Converter:
    def __init__(self, runtime):
        self.r=runtime
        self.bot=runtime.bot
        self.app=runtime.app
        self.jobs: dict[tuple[int,int],Job]={}
        self.progress_ids={}
        self.tasks=set()
        self.guard_lock=asyncio.Lock()
        self.convert_gate=asyncio.Semaphore(1)
        self.limits=defaultdict(deque)
        self.plain_limiter=defaultdict(deque)
        self.storage=Path(runtime.s.config.data_dir) / 'str29_tmp'
        self.storage.mkdir(parents=True,exist_ok=True,mode=0o700)
        os.chmod(self.storage,0o700)
        self._cleanup_stale()
        self.plain_protected=False

    def _cleanup_stale(self):
        now=time.time()
        for item in list(self.storage.iterdir()):
            try:
                if item.is_dir() and not item.is_symlink() and item.name.startswith('str29_') and now-item.stat().st_mtime>CLEAN_AGE:
                    shutil.rmtree(item)
            except OSError:pass

    def _allowed(self,update):
        chat=update.effective_chat
        return bool(chat and chat.type in ('group','supergroup') and self.r.allowed(int(chat.id)))

    def _admit(self,chat,user):
        key=(chat,user)
        now=time.monotonic(); q=self.limits[key]
        while q and now-q[0]>60:q.popleft()
        if len(q)>=3:return False
        q.append(now)
        if len(self.limits)>2000:self.limits=defaultdict(deque,{k:v for k,v in self.limits.items() if v and now-v[-1]<90})
        return True

    async def _staff(self,chat,user,right=None):
        try:
            member=await self.bot.get_chat_member(chat,user)
            role=str(member.status)
            return role in ('creator','owner') or (role=='administrator' and (not right or bool(getattr(member,right,False))))
        except Exception:
            LOG.warning('staff permission check unavailable')
            return False

    def _spawn(self,coroutine,tag):
        task=asyncio.create_task(coroutine,name='str29_'+tag)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def _status(self,job,pct,stage,force=False):
        now=time.monotonic()
        if (not force and (pct<=job.pct or now-job.last_edit<4)):
            return
        job.pct=pct;job.last_edit=now
        try:
            await self.bot.edit_message_text(chat_id=job.chat,message_id=job.status_id,
                text=f'{pct}% in process\n{stage}')
        except Exception as exc:
            # Progress editing must never interrupt conversion or trigger a 429 storm.
            LOG.debug('str progress edit unavailable: %s',type(exc).__name__)

    async def command(self,update,context):
        if not self._allowed(update):raise ApplicationHandlerStop
        msg=update.effective_message
        user=update.effective_user
        if not msg or not user or getattr(msg,'sender_chat',None):raise ApplicationHandlerStop
        replied=getattr(msg,'reply_to_message',None)
        media=can_be_media(replied) if replied else None
        if not media:
            await msg.reply_text('Responda a um vídeo ou áudio com str.',do_quote=False)
            raise ApplicationHandlerStop
        size=getattr(media,'file_size',None)
        if size is not None and size>SOURCE_LIMIT:
            await msg.reply_text('Arquivo acima do limite de download da Bot API pública (20 MB).',do_quote=False)
            raise ApplicationHandlerStop
        key=(int(msg.chat_id),int(user.id))
        async with self.guard_lock:
            if key in self.jobs:
                await msg.reply_text('Você já possui uma conversão ativa neste grupo.',do_quote=False)
                raise ApplicationHandlerStop
            if len(self.jobs)>=MAX_GLOBAL_JOBS:
                await msg.reply_text('Conversor ocupado. Tente novamente quando uma conversão terminar.',do_quote=False)
                raise ApplicationHandlerStop
            if not self._admit(*key):
                raise ApplicationHandlerStop
            report=await msg.reply_text('0% in process',do_quote=False)
            folder=Path(tempfile.mkdtemp(prefix='str29_',dir=self.storage))
            job=Job(chat=key[0],user=key[1],source_id=media.file_id,
                request_id=msg.message_id,status_id=report.message_id,directory=folder,
                thread_id=getattr(msg,'message_thread_id',None))
            self.jobs[key]=job
            self.progress_ids[(job.chat,job.status_id)]=key
            job.task=self._spawn(self._run(job),'convert')
        raise ApplicationHandlerStop

    async def _ffprobe(self,path):
        p=await asyncio.create_subprocess_exec('ffprobe','-v','error','-show_entries','format=duration',
                  '-of','default=noprint_wrappers=1:nokey=1',str(path),
                  stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
        try:
            out,_=await asyncio.wait_for(p.communicate(),timeout=12)
        except asyncio.TimeoutError:
            p.kill();await p.wait();raise RuntimeError('ffprobe excedeu o tempo limite')
        try:return float(out.decode().strip())
        except (TypeError,ValueError):return 0.

    async def _encode(self,job,source,duration):
        args=['ffmpeg','-hide_banner','-nostdin','-loglevel','error','-y',
              '-filter_threads','1','-threads','1','-i',str(source),'-map','0:a:0','-vn','-sn','-dn',
              '-c:a','libmp3lame','-b:a','192k','-ar','44100','-ac','2','-id3v2_version','3',
              '-progress','pipe:1','-nostats',str(job.tmp_mp3)]
        if shutil.which('nice'):args=['nice','-n','10']+args
        p=await asyncio.create_subprocess_exec(*args,stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE)
        job.process=p
        errtask=asyncio.create_task(p.stderr.read(4096))
        try:
            while True:
                line=await asyncio.wait_for(p.stdout.readline(),timeout=90)
                if not line:break
                try:
                    field,value=line.decode('utf-8','replace').strip().split('=',1)
                    if field in ('out_time_us','out_time_ms'):
                        seconds=int(value)/1_000_000
                        await self._status(job,progress_pct(seconds,duration),'Convertendo áudio')
                except (ValueError,TypeError):pass
            returncode=await asyncio.wait_for(p.wait(),timeout=15)
            stderr=(await errtask).decode('utf-8','replace')
            if returncode!=0:
                LOG.warning('str ffmpeg failed exit=%s detail=%s',returncode,stderr[-200:])
                raise RuntimeError('Arquivo sem trilha de áudio utilizável ou falha no FFmpeg')
        except BaseException:
            if p.returncode is None:
                p.terminate()
                try:await asyncio.wait_for(p.wait(),timeout=3)
                except asyncio.TimeoutError:p.kill();await p.wait()
            raise
        finally:
            if not errtask.done():errtask.cancel()
            job.process=None

    async def _run(self,job):
        try:
            async with self.convert_gate:
                if job.cancelled:return
                await self._status(job,2,'Recebendo mídia',True)
                src=job.directory/'source.bin'
                obj=await self.bot.get_file(job.source_id)
                if getattr(obj,'file_size',None) and obj.file_size>SOURCE_LIMIT:
                    raise RuntimeError('Arquivo acima do limite de download (20 MB)')
                # PTB 22.x download_to_drive can synchronously write bytes on the
                # event loop. Keep this bounded (20 MB) and write in a thread
                # so voice and callbacks remain responsive.
                raw=await obj.download_as_bytearray(read_timeout=120,connect_timeout=20,pool_timeout=20)
                if len(raw)>SOURCE_LIMIT:
                    raise RuntimeError('Arquivo acima do limite de download (20 MB)')
                await asyncio.to_thread(src.write_bytes,raw)
                del raw
                if src.stat().st_size>SOURCE_LIMIT:
                    raise RuntimeError('Arquivo acima do limite de download (20 MB)')
                await self._status(job,15,'Convertendo áudio',True)
                duration=await self._ffprobe(src)
                if duration>MAX_DURATION:
                    raise RuntimeError('Áudio maior que 30 minutos: limite conservador para MP3 via Bot API pública')
                if duration<=0:
                    LOG.info('str ffprobe duration unknown; FFmpeg will validate audio')
                job.tmp_mp3=job.directory/'converted.mp3'
                job.stage='encoding'
                await self._encode(job,src,duration)
                if not job.tmp_mp3.is_file() or not job.tmp_mp3.stat().st_size:
                    raise RuntimeError('A mídia não contém áudio válido')
                if job.tmp_mp3.stat().st_size>OUTPUT_LIMIT:
                    raise RuntimeError('MP3 excedeu o limite de envio da Bot API pública')
                src.unlink(missing_ok=True)
                job.stage='artist'
                await self._status(job,100,'Áudio pronto',True)
                prompt_text='Artista\nResponda com o nome (mín. 1 caractere).'
                try:
                    prompt=await self.bot.send_message(chat_id=job.chat, text=prompt_text,
                        reply_markup=ForceReply(selective=True),reply_to_message_id=job.request_id,
                        message_thread_id=job.thread_id)
                except Exception:
                    # The original /str command may have been deleted during
                    # conversion. Preserve output instead of discarding it.
                    prompt=await self.bot.send_message(chat_id=job.chat,text=prompt_text,
                        reply_markup=ForceReply(selective=False),message_thread_id=job.thread_id)
                job.prompt_id=prompt.message_id
                self.progress_ids[(job.chat,job.prompt_id)]=(job.chat,job.user)
                job.expiry_task=self._spawn(self._expire(job, W_IDLE),'expiry')
        except asyncio.CancelledError:
            job.cancelled=True
            raise
        except Exception as exc:
            LOG.warning('str conversion failed: %s',type(exc).__name__)
            await self._status(job,job.pct,'Não foi possível converter este arquivo.',True)
            try:await self.bot.send_message(chat_id=job.chat,text=str(exc)[:220],message_thread_id=job.thread_id)
            except Exception:pass
            await self._forget(job)

    async def _expire(self,job,seconds):
        await asyncio.sleep(seconds)
        if self.jobs.get((job.chat,job.user)) is job and job.stage in ('artist','title','cover'):
            await self._forget(job)
            try:await self.bot.send_message(job.chat,'Conversão expirada. Use str novamente.',message_thread_id=job.thread_id)
            except Exception:pass

    async def _cover_from_url(self, url: str) -> bytes:
        """Download only from a pinned ImgBB host, never using credentials/APIs."""
        import httpx
        kind, remote=_cover_url(url)
        timeout=httpx.Timeout(connect=4.,read=9.,write=4.,pool=4.)
        async with httpx.AsyncClient(timeout=timeout,follow_redirects=False,
                                     trust_env=False) as client:
            if kind=='page':
                # Page can redirect from imgbb.com to ibb.co; never follow
                # arbitrary destinations, and never allow an unbounded body.
                for _ in range(3):
                    async with client.stream('GET',remote,headers={'Accept':'text/html'}) as page:
                        if page.status_code in (301,302,303,307,308):
                            from urllib.parse import urljoin
                            next_url=urljoin(remote,page.headers.get('location',''))
                            next_kind,remote=_cover_url(next_url)
                            if next_kind=='image':
                                direct=remote;break
                            continue
                        if page.status_code!=200 or 'text/html' not in page.headers.get('content-type','').lower():
                            raise ValueError('Página ImgBB indisponível')
                        payload=bytearray()
                        async for chunk in page.aiter_bytes():
                            payload.extend(chunk)
                            if len(payload)>400_000:raise ValueError('Página ImgBB muito grande')
                        parser=_ImgBBMeta();parser.feed(payload.decode('utf-8','replace'))
                        for candidate in parser.matches:
                            try:
                                k,direct=_cover_url(candidate)
                                if k=='image':break
                            except (ValueError,TypeError):continue
                        else:raise ValueError('Página não expõe uma imagem ImgBB válida; use o link direto')
                        break
                else:raise ValueError('Redirecionamentos ImgBB em excesso')
                # BEHANC_OPTIMIZER_62948: redirect-to-image already sets direct.
                # Re-reading parser here crashes when ImgBB returned 302 to i.ibb.co.
            else:direct=remote
            async with client.stream('GET',direct,headers={'Accept':'image/jpeg,image/png,image/webp'}) as response:
                if response.status_code!=200:
                    raise ValueError('Imagem ImgBB indisponível')
                ctype=response.headers.get('content-type','').lower().split(';',1)[0].strip()
                if ctype not in ('image/jpeg','image/png','image/webp','application/octet-stream'):
                    raise ValueError('Resposta não é uma imagem')
                sz=response.headers.get('content-length','')
                if sz.isdigit() and int(sz)>MAX_COVER_BYTES:raise ValueError('Imagem excede 6 MB')
                data=bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data)>MAX_COVER_BYTES:raise ValueError('Imagem excede 6 MB')
                if not _image_magic(data):raise ValueError('Imagem inválida')
                return bytes(data)

    async def _cover_from_telegram(self, media) -> bytes:
        if media is None or not getattr(media,'file_id',None):raise ValueError('Responda a uma fotografia JPEG')
        sz=getattr(media,'file_size',None)
        if sz and sz>MAX_COVER_BYTES:raise ValueError('Imagem excede 6 MB')
        item=await self.bot.get_file(media.file_id)
        if getattr(item,'file_size',None) and item.file_size>MAX_COVER_BYTES:
            raise ValueError('Imagem excede 6 MB')
        raw=await item.download_as_bytearray(read_timeout=50,connect_timeout=15,pool_timeout=20)
        if len(raw)>MAX_COVER_BYTES:raise ValueError('Imagem excede 6 MB')
        if not _jpeg_magic(raw):raise ValueError('Envie uma fotografia JPEG')
        return bytes(raw)

    async def _normalize_cover(self,job:Job,raw:bytes):
        """Decode and bound image dimensions using local FFmpeg; create ID3 cover and API thumbnail."""
        source=job.directory/'cover_input.bin'
        await asyncio.to_thread(source.write_bytes,raw)
        cover=job.directory/'cover.jpg'
        thumb=job.directory/'thumb.jpg'
        try:
            for size,path in ((600,cover),(320,thumb)):
                # Preserve the image aspect ratio; no invented crop or graphics.
                vf=(f'scale={size}:{size}:force_original_aspect_ratio=decrease:'
                    f'flags=lanczos,pad={size}:{size}:(ow-iw)/2:(oh-ih)/2:color=black')
                args=['ffmpeg','-hide_banner','-nostdin','-loglevel','error','-y',
                    '-probesize','1024k','-analyzeduration','1000000','-i',str(source),
                    '-map','0:v:0','-frames:v','1','-vf',vf,'-c:v','mjpeg','-q:v','5',
                    '-update','1',str(path)]
                p=await asyncio.create_subprocess_exec(*args,stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE)
                try:
                    _,err=await asyncio.wait_for(p.communicate(),timeout=16)
                except asyncio.TimeoutError:
                    p.kill();await p.wait();raise ValueError('Tempo excedido ao processar a capa')
                if p.returncode!=0 or not path.is_file():
                    LOG.debug('str cover normalization failed: %s',err[-120:])
                    raise ValueError('Não foi possível decodificar esta imagem')
            if thumb.stat().st_size>=195*1024:
                raise ValueError('Miniatura muito grande; escolha outra capa')
            if cover.stat().st_size>850*1024:raise ValueError('Imagem de capa muito grande')
            return cover,thumb
        finally:
            source.unlink(missing_ok=True)

    async def _set_cover(self,job:Job, *, media=None,url=None, skip=False):
        """Single-use cover state transition, resilient to concurrent group replies."""
        async with job.cover_lock:
            if job.stage!='cover' or job.cancelled or self.jobs.get((job.chat,job.user)) is not job:
                return False
            if skip:
                job.cover_jpeg=None;job.cover_thumb=None
            else:
                data=await (self._cover_from_url(url) if url is not None else self._cover_from_telegram(media))
                job.cover_jpeg,job.cover_thumb=await self._normalize_cover(job,data)
            job.stage='sending'
            job.task=self._spawn(self._send(job),'send')
            return True

    async def _retag(self,job):
        source=job.tmp_mp3
        target=job.directory/'ready.mp3'
        args=['ffmpeg','-hide_banner','-nostdin','-loglevel','error','-y','-i',str(source)]
        if job.cover_jpeg:
            args+=['-i',str(job.cover_jpeg)]
        args+=['-map','0:a:0']
        if job.cover_jpeg:
            args+=['-map','1:v:0']
        args+=['-c:a','copy','-id3v2_version','3',
               '-metadata','artist='+job.artist,'-metadata','title='+job.title]
        if job.cover_jpeg:
            args+=['-c:v','mjpeg','-disposition:v:0','attached_pic',
                  '-metadata:s:v','title=Album cover',
                  '-metadata:s:v','comment=Cover (front)']
        args += [str(target)]
        p=await asyncio.create_subprocess_exec(*args,stdout=asyncio.subprocess.DEVNULL,
              stderr=asyncio.subprocess.PIPE)
        try:
            _,err=await asyncio.wait_for(p.communicate(),timeout=35)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
            raise RuntimeError('Tempo excedido ao finalizar os metadados MP3')
        if p.returncode!=0:
            LOG.warning('str metadata failed code=%s stderr=%s',p.returncode,err[-200:].decode('utf-8','replace'))
            raise RuntimeError('Falha ao inserir os metadados ou a capa no MP3')
        if not target.is_file() or not target.stat().st_size or target.stat().st_size>OUTPUT_LIMIT:
            raise RuntimeError('MP3 indisponível ou acima de 49 MB')
        return target

    async def text_reply(self,update,context):
        if not self._allowed(update) or not update.message or not update.effective_user:return
        msg=update.message
        reply=getattr(msg,'reply_to_message',None)
        key=(int(msg.chat_id),int(update.effective_user.id))
        job=self.jobs.get(key)
        if not job:return
        txt=(msg.text or '').strip()
        if job.stage=='cover' and reply and (reply.message_id==job.prompt_id or
               (txt.lower()=='strcapa' and cover_media(reply))):
            if txt.lower()=='strcapa' and cover_media(reply):
                action=dict(media=cover_media(reply))
            elif txt.lower() in COVER_SKIP:
                action=dict(skip=True)
            elif txt.lower().startswith('https://'):
                action=dict(url=txt)
            else:
                await msg.reply_text('Capa: envie link ImgBB, JPEG ou Pular.',do_quote=False)
                raise ApplicationHandlerStop
            await self._cover_action(job,msg,action)
            raise ApplicationHandlerStop
        if not reply or job.stage not in ('artist','title') or reply.message_id!=job.prompt_id:return
        if not valid_tag(txt):
            await msg.reply_text('Nome inválido. Utilize 1 a 100 caracteres.',do_quote=False)
            raise ApplicationHandlerStop
        if job.stage=='artist':
            job.artist=txt
            job.stage='title'
            prompt=await msg.reply_text('Título\nResponda com o nome da música.',
                do_quote=False,reply_markup=ForceReply(selective=True))
            job.prompt_id=prompt.message_id
            self.progress_ids[(job.chat,job.prompt_id)]=key
        elif job.stage=='title':
            job.title=txt
            job.stage='cover'
            prompt=await msg.reply_text('Capa · opcional\nJPEG, link ImgBB ou Pular.\nPara usar foto do grupo, responda à imagem com /strcapa.',
                do_quote=False,reply_markup=ForceReply(selective=True))
            job.prompt_id=prompt.message_id
            self.progress_ids[(job.chat,job.prompt_id)]=key
        raise ApplicationHandlerStop

    async def _cover_action(self,job,msg,action):
        try:
            succeeded=await self._set_cover(job,**action)
            if succeeded:
                try:await self.bot.edit_message_text(chat_id=job.chat,message_id=job.prompt_id,
                    text='Capa aplicada' if job.cover_jpeg else 'Sem capa')
                except Exception:pass
        except (ValueError,TimeoutError) as exc:
            await msg.reply_text('Capa inválida: '+str(exc)[:130]+'. Tente novamente ou responda Pular.',do_quote=False)
        except Exception as exc:
            LOG.warning('str cover retrieval failed: %s',type(exc).__name__)
            await msg.reply_text('Não foi possível obter a capa. Tente outro JPEG/link ou Pular.',do_quote=False)

    async def cover_media_reply(self,update,context):
        if not self._allowed(update) or not update.effective_user:return
        msg=update.effective_message
        if not msg:return
        key=(int(msg.chat_id),int(update.effective_user.id));job=self.jobs.get(key)
        if not job or job.stage!='cover':return
        reply=getattr(msg,'reply_to_message',None)
        if not reply or reply.message_id!=job.prompt_id:return
        media=cover_media(msg)
        if media:
            await self._cover_action(job,msg,dict(media=media))
            raise ApplicationHandlerStop

    async def cover_command(self,update,context):
        if not self._allowed(update) or not update.effective_user:return
        msg=update.effective_message
        if not msg:return
        key=(int(msg.chat_id),int(update.effective_user.id));job=self.jobs.get(key)
        if not job or job.stage!='cover':return
        replied=getattr(msg,'reply_to_message',None)
        media=cover_media(replied)
        args=getattr(context,'args',None) or []
        if media:
            await self._cover_action(job,msg,dict(media=media))
        elif len(args)==1 and args[0].startswith('https://'):
            await self._cover_action(job,msg,dict(url=args[0]))
        else:
            await msg.reply_text('Responda a uma fotografia JPEG com /strcapa.',do_quote=False)
        raise ApplicationHandlerStop

    async def _send(self,job):
        try:
            out=await self._retag(job)
            with out.open('rb') as fd:
                if job.cover_thumb:
                    with job.cover_thumb.open('rb') as thumb:
                        await self.bot.send_audio(chat_id=job.chat,audio=fd,thumbnail=thumb,
                            title=job.title,performer=job.artist,
                            filename=safe_filename(job.artist,job.title),
                            message_thread_id=job.thread_id,
                            write_timeout=120,read_timeout=120,connect_timeout=20,pool_timeout=20)
                else:
                    await self.bot.send_audio(chat_id=job.chat,audio=fd,
                        title=job.title,performer=job.artist,
                        filename=safe_filename(job.artist,job.title),
                        message_thread_id=job.thread_id,
                        write_timeout=120,read_timeout=120,connect_timeout=20,pool_timeout=20)
            await self._forget(job)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('str sending failed: %s',type(exc).__name__)
            try:await self.bot.send_message(job.chat,'Falha no envio do MP3. '+str(exc)[:140],message_thread_id=job.thread_id)
            except Exception:pass
            await self._forget(job)

    async def _forget(self,job):
        key=(job.chat,job.user)
        if self.jobs.get(key) is job:self.jobs.pop(key,None)
        for k,v in list(self.progress_ids.items()):
            if v==key:self.progress_ids.pop(k,None)
        if job.directory.exists():
            try:
                await asyncio.to_thread(shutil.rmtree,job.directory)
            except OSError:
                LOG.debug('str temporary removal deferred')
        exp=job.expiry_task
        if exp is not None and exp is not asyncio.current_task() and not exp.done():
            exp.cancel()
        job.expiry_task=None
        job.stage='closed'

    async def status(self,update,context):
        if not self._allowed(update):raise ApplicationHandlerStop
        chat=int(update.effective_chat.id); uid=int(update.effective_user.id)
        staff=await self._staff(chat,uid)
        jobs=[j for j in self.jobs.values() if j.chat==chat and (staff or j.user==uid)]
        if not jobs:txt='Nenhuma conversão ativa.'
        else:txt='Conversões ativas: '+', '.join(f'{j.user} · {j.pct}% · {j.stage}' for j in jobs[:5])
        await update.effective_message.reply_text(txt,do_quote=False)
        raise ApplicationHandlerStop

    async def cancel(self,update,context):
        if not self._allowed(update):raise ApplicationHandlerStop
        chat=int(update.effective_chat.id); uid=int(update.effective_user.id)
        staff=await self._staff(chat,uid, right='can_delete_messages')
        reply=getattr(update.effective_message,'reply_to_message',None)
        key=(chat,uid)
        if reply:
            candidate=self.progress_ids.get((chat,reply.message_id))
            if candidate:
                if candidate[1]!=uid and not staff:
                    await update.effective_message.reply_text('Somente o autor ou um administrador autorizado pode cancelar esta conversão.',do_quote=False)
                    raise ApplicationHandlerStop
                key=candidate
        job=self.jobs.get(key)
        if not job:
            await update.effective_message.reply_text('Nenhuma conversão correspondente.',do_quote=False)
            raise ApplicationHandlerStop
        job.cancelled=True
        if job.task and not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task,return_exceptions=True)
        await self._forget(job)
        await update.effective_message.reply_text('Conversão cancelada.',do_quote=False)
        raise ApplicationHandlerStop

    async def staff_commands(self,update,context):
        if not self._allowed(update):raise ApplicationHandlerStop
        chat=int(update.effective_chat.id);uid=int(update.effective_user.id)
        if not await self._staff(chat,uid):
            raise ApplicationHandlerStop
        txt='Comandos de administração do grupo: '+', '.join(ADMIN_LIST)+'.\nPermissões nativas do Telegram são respeitadas. Comandos exclusivos do proprietário permanecem privados.'
        await update.effective_message.reply_text(txt,do_quote=False)
        raise ApplicationHandlerStop

    def protect_bare(self):
        """Wrap actual bare handler instead of shadowing other modules/handlers."""
        found=[]
        for group,handlers in list(self.app.handlers.items()):
            for handler in handlers:
                cb=getattr(handler,'callback',None)
                if (getattr(cb,'__name__','')=='bare' or
                    getattr(getattr(cb,'__wrapped__',None),'__name__','')=='bare'):
                    found.append(handler)
        if len(found)!=1:
            LOG.warning('STR29 | barless guard SAFE SKIP: bare handler unresolved (%s)',len(found))
            return
        handler=found[0]
        original=handler.callback
        if getattr(original,'_behanc29_gate',False):return

        async def guarded(update,context):
            msg=getattr(update,'effective_message',None)
            if not msg or not getattr(msg,'text',None):return await original(update,context)
            text=msg.text
            if not text.startswith(('/', '.')):
                return None
            if not text.split():return None
            first=text.split(None,1)[0]
            from bot.behanc_v62862.capabilities import registered
            if first not in registered(self.app):return await original(update,context)
            if not readable_bare(text,reply=bool(getattr(msg,'reply_to_message',None)),entities=getattr(msg,'entities',())):
                raise ApplicationHandlerStop
            chat=getattr(update,'effective_chat',None);user=getattr(update,'effective_user',None)
            if chat and user and chat.type in ('group','supergroup'):
                now=time.monotonic();key=(int(chat.id),int(user.id));q=self.plain_limiter[key]
                while q and now-q[0]>=15:q.popleft()
                if len(q)>=5:raise ApplicationHandlerStop
                q.append(now)
                if len(self.plain_limiter)>2000:
                    self.plain_limiter=defaultdict(deque,{k:v for k,v in self.plain_limiter.items() if v and now-v[-1]<60})
            return await original(update,context)
        guarded.__name__='bare';guarded.__wrapped__=original
        guarded._behanc29_gate=True
        handler.callback=guarded
        self.plain_protected=True


def install(runtime):
    existing=getattr(runtime,'behanc_str29',None)
    if existing:return existing
    svc=Converter(runtime)
    # Public group conversions must remain public even for accounts promoted
    # with the reputation badge. The existing privileged/OWNER gates stay intact.
    try:
        from bot.behanc_v62864 import runtime as v64
        v64.PUBLIC=frozenset(set(v64.PUBLIC) | {'str','strstatus','strcancel'})
    except ImportError:
        pass
    try:
        from bot.behanc_v62862 import capabilities as cap, commands as cmd, runtime as base
        cap.ADMIN=frozenset(set(cap.ADMIN) | {'staff'})
        base.ADMIN=frozenset(set(base.ADMIN) | {'staff'})
        descriptions={'str':'convert replied media to MP3',
                      'strstatus':'view ongoing MP3 conversions',
                      'strcancel':'cancel a conversion',
                      'staff':'view group administrator tools',
                      'strcapa':'set JPEG artwork for an active MP3 conversion'}
        for name,description in descriptions.items():
            cmd.DESCRIPTIONS.setdefault(name,description)
    except ImportError:
        pass
    configs=[
      (MessageHandler(filters.TEXT & ~filters.COMMAND,svc.text_reply),-1_000_001),
      (MessageHandler(filters.PHOTO | filters.Document.IMAGE,svc.cover_media_reply),-1_000_001),
      (CommandHandler('strcapa',svc.cover_command),-999_960),
      (CommandHandler('str',svc.command),-999_960),
      (CommandHandler('strstatus',svc.status),-999_960),
      (CommandHandler('strcancel',svc.cancel),-999_960),
      (CommandHandler('staff',svc.staff_commands),-999_960),
    ]
    for handler,group in configs:
        runtime.app.add_handler(handler,group=group)
        if callable(getattr(runtime,'wrap_handler',None)):
            runtime.wrap_handler(handler)
    svc.protect_bare()
    runtime.behanc_str29=svc
    LOG.info('STR29.02 ready | ffmpeg MP3 artwork, ImgBB/JPEG cover, compact metadata workflow')
    return svc
