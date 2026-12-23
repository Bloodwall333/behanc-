"""Deliver only a voice note, replying to the requesting command message."""
from __future__ import annotations
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import signal
import sys
import tempfile
import time

from telegram import ReplyParameters
from . import kordix119
from telegram.error import BadRequest, RetryAfter
from telegram.ext import ApplicationHandlerStop, CommandHandler
from ..behanc_maintenance.serial import SerialQueue, QueueFullError, QueueClosedError
from ..behanc_maintenance.delivery import send_with_recovery

LOG = logging.getLogger('behanc.tts')
GROUP = -999_980
DESCRIPTION = 'read the replied text aloud'


def child_environment():
    keys = {'PATH','LANG','LC_ALL','LC_CTYPE','TMPDIR','TMP','TEMP','SYSTEMROOT',
            'SSL_CERT_FILE','SSL_CERT_DIR','REQUESTS_CA_BUNDLE','CURL_CA_BUNDLE',
            'HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','NO_PROXY',
            'WS_PROXY','WSS_PROXY','ws_proxy','wss_proxy',
            'http_proxy','https_proxy','all_proxy','no_proxy'}
    env = {k:v for k,v in os.environ.items() if k in keys}
    env.update({'PYTHONUNBUFFERED':'1','OMP_NUM_THREADS':'1','OPENBLAS_NUM_THREADS':'1'})
    return env


async def stop_process(process):
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid,signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        async with asyncio.timeout(2):
            await process.wait()
    except TimeoutError:
        try:
            os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()


@dataclass(frozen=True)
class Request:
    chat: int
    message: int
    thread: int | None
    user: int
    text: str
    hint: str
    voice: str = ''
    lang: str = 'auto'
    requester_name: str = ''
    requester_username: str | None = None


class Runtime:
    def __init__(self,app,service):
        self.app,self.s = app,service
        self.folder = Path(service.config.data_dir)/'tts'
        self.python = self.folder/'runtime'/'bin'/'python'
        self.worker = Path(__file__).with_name('worker.py')
        self.slots = asyncio.Semaphore(1)
        self.queue = SerialQueue('tts', max_pending=12)
        self.tasks = set()  # preserved for compatible status integrations
        self.seen = OrderedDict()
        self.cache = OrderedDict()
        self.inflight = {}
        self.users = set()
        self.closed = False
        self._launch_python = None

    def note(self,event,request=None,kind=''):
        # INFO is intentionally local and does not enter error-alert pipelines.
        # Failures remain inspectable without any public or private warning.
        LOG.info('tts event=%s chat=%s request=%s kind=%s',event,
                 getattr(request,'chat',None),getattr(request,'message',None),kind)

    async def allowed(self,update):
        chat = update.effective_chat
        if not chat:
            return False
        if chat.type=='private':
            return True
        if chat.type not in ('group','supergroup'):
            return False
        for obj,name in ((getattr(self.s,'multigroup',None),'is_allowed'),
                         (getattr(self.s,'behanc62',None),'allowed')):
            method = getattr(obj,name,None)
            if callable(method):
                return bool(method(chat.id))
        primary = getattr(getattr(getattr(self.s,'voice',None),'cfg',None),'chat_id',0)
        if chat.id==primary:
            return True
        async with asyncio.timeout(3):
            row = await self.s.db.group(chat.id)
        return bool(row and row.get('active',1))

    async def handle(self,update,context):
        try:
            await self.admit(update)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.note('admission_failed',kind=type(exc).__name__)
        # Prevent generic help/unknown-command fallbacks and duplicate TTS.
        raise ApplicationHandlerStop

    async def admit(self,update):
        message,user = update.message,update.effective_user
        if self.closed or not message or not user or user.is_bot or not await self.allowed(update):
            return
        source = getattr(message,'reply_to_message',None)
        text = getattr(source,'text',None)
        if not isinstance(text,str) or not text.strip() or len(text)>65_536:
            try:
                await message.reply_text('reply to a text message with /tts to hear it')
            except Exception:
                pass
            return
        key = (message.chat_id,message.message_id)
        now = time.monotonic()
        while self.seen and (len(self.seen)>2048 or now-next(iter(self.seen.values()))>600):
            self.seen.popitem(last=False)
        if key in self.seen:
            return
        actor = (message.chat_id,user.id)
        if len(self.tasks)>=12:
            self.note('busy')
            await self.tell(message,'too many voice notes in line rn, try again in a min')
            return
        try:
            voice_config = kordix119.read_settings(self.folder)['voice']
        except kordix119.KordixError as exc:
            self.note('config_invalid',kind=exc.code)
            await self.tell(message,"voice settings are broken on my side, the owner has to fix them")
            return
        voice, lang = kordix119.parse_choices(getattr(message,'text',''),voice_config)
        request = Request(message.chat_id,message.message_id,
            getattr(message,'message_thread_id',None),user.id,text,
            str(getattr(user,'language_code',None) or 'pt'),voice,lang,
            str(getattr(user,'full_name','') or ''),getattr(user,'username',None))
        try:
            position = self.queue.submit(lambda: self.perform(request))
        except (QueueFullError, QueueClosedError):
            self.note('queue_full', request)
            await self.tell(message,'too many voice notes in line rn, try again in a min')
            return
        self.note('queued', request, 'position='+str(position))
        self.seen[key] = now

    @staticmethod
    async def tell(message, text):
        try:
            await message.reply_text(text)
        except Exception:
            pass

    def python_candidates(self):
        """Use isolated runtime first; fall back only to a verified local Python.

        A file can exist and have the executable bit yet fail execve (e.g. a
        broken ELF loader or an invalid venv interpreter under PRoot).
        """
        candidates = [self.python,self.python.with_name('python3'),
                      self.python.with_name('python'+str(sys.version_info.major)+'.'+str(sys.version_info.minor)),
                      Path(sys.executable)]
        seen=set()
        for candidate in candidates:
            key=str(candidate)
            if key in seen:continue
            seen.add(key)
            if candidate.is_file() and os.access(candidate,os.X_OK):
                yield candidate

    async def probe_python(self,candidate,request):
        """Real exec + actual synthesis dependencies; only the interpreter is tested."""
        env=child_environment()
        proc=None
        try:
            proc=await asyncio.create_subprocess_exec(str(candidate),'-I','-c',
                'import edge_tts,gtts,langdetect;print("ok")',
                stdin=asyncio.subprocess.DEVNULL,stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,env=env,start_new_session=True)
            out,_=await asyncio.wait_for(proc.communicate(),timeout=5)
            return proc.returncode==0 and out.strip()==b'ok'
        except (FileNotFoundError,PermissionError,OSError) as exc:
            self.note('python_probe_failed',request,
                'candidate='+candidate.name+';error='+type(exc).__name__+
                ';errno='+str(getattr(exc,'errno',None)))
            return False
        except asyncio.TimeoutError:
            self.note('python_probe_failed',request,'candidate='+candidate.name+';error=TimeoutError')
            return False
        finally:
            if proc is not None:
                await stop_process(proc)

    async def select_python(self,request):
        if self._launch_python is not None and self._launch_python.is_file():
            return self._launch_python
        for candidate in self.python_candidates():
            if await self.probe_python(candidate,request):
                self._launch_python=candidate
                if candidate!=self.python:
                    self.note('python_fallback_selected',request,'candidate='+candidate.name)
                return candidate
        raise RuntimeError('tts_python_unlaunchable_or_dependencies_missing')

    async def synthesize(self,request,directory):
        try:
            return await kordix119.synthesize(request,directory,self.folder)
        except kordix119.KordixError as exc:
            self.note('provider_failed',request,exc.code)
            raise

    async def deliver(self,request,voice,*,duration=None):
        fields = {'chat_id':request.chat,'voice':voice,
            'request_message_id':request.message,
            'requester_id':request.user,
            'requester_name':request.requester_name,
            'requester_username':request.requester_username,
            'thread_id':request.thread,
            'tracker':getattr(self.s,'behanc_delivery_tracker',None),
            'read_timeout':35,'write_timeout':90,'connect_timeout':10,'pool_timeout':10}
        if duration is not None:
            fields['duration'] = max(1,round(duration))
        try:
            return await send_with_recovery(self.s.bot,'send_voice',**fields)
        except RetryAfter as exc:
            delay = exc.retry_after.total_seconds() if hasattr(exc.retry_after,'total_seconds') else float(exc.retry_after)
            if delay>12:
                raise
            await asyncio.sleep(max(0,delay)+.1)
            return await send_with_recovery(self.s.bot,'send_voice',**fields)

    async def perform(self,request):
        leader, future, sending = False, None, False
        digest = hashlib.sha256((str(request.chat)+'|'+request.hint+'|'+request.voice+'|'+request.lang+'|'+request.text).encode()).hexdigest()
        try:
            now = time.monotonic()
            while self.cache and (len(self.cache)>256 or now-next(iter(self.cache.values()))[0]>1800):
                self.cache.popitem(last=False)
            cached = self.cache.get(digest)
            if cached:
                try:
                    await self.deliver(request,cached[1])
                    return
                except BadRequest as exc:
                    # A definitive invalid file_id can be regenerated. Missing
                    # reply targets and permission errors must stay silent.
                    if not any(t in str(exc).lower() for t in ('wrong file identifier','file_id','file reference expired')):
                        raise
                    self.cache.pop(digest,None)
            future = self.inflight.get(digest)
            if future is not None:
                file_id = await asyncio.shield(future)
                if file_id:
                    await self.deliver(request,file_id)
                return
            future = asyncio.get_running_loop().create_future()
            self.inflight[digest] = future
            leader = True
            async with self.slots:
                if self.closed:
                    return
                for attempt in range(2):
                    sending=False
                    try:
                        self.folder.mkdir(parents=True,exist_ok=True,mode=0o700)
                        with tempfile.TemporaryDirectory(prefix='job_',dir=self.folder) as directory:
                            # Retry once only if a pre-send temporary file disappears.
                            path,data = await self.synthesize(request,directory)
                            with path.open('rb') as voice:
                                # No retransmission after a send has been attempted.
                                sending=True
                                sent = await self.deliver(request,voice,duration=data.get('duration'))
                        break
                    except FileNotFoundError as missing:
                        # Only retry if no send_voice was attempted. A remote
                        # delivery failure has an unknown result and must not repeat.
                        if sending or attempt:
                            raise
                        name=Path(str(missing.filename or 'unknown')).name[:60]
                        self.note('presend_missing_retry',request,'FileNotFoundError:'+name)
                        continue
                file_id = getattr(getattr(sent,'voice',None),'file_id',None)
                if file_id:
                    self.cache[digest] = (time.monotonic(),file_id)
                future.set_result(file_id)
                self.note('delivered',request,'+'.join(data.get('providers',[])))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Diagnostic only: never log the replied text or sensitive paths.
            reason = type(exc).__name__
            if isinstance(exc, FileNotFoundError):
                name = Path(str(exc.filename)).name if exc.filename else 'unknown'
                reason += ':' + name[:80]
            self.note('failed',request,reason+';phase=presend_or_delivery')
            if leader and not sending:   # nothing was sent: say so instead of staying silent
                try:
                    await self.s.bot.send_message(request.chat,"couldn't make that voice note, try again in a bit",
                                                message_thread_id=request.thread)
                except Exception:
                    pass
        finally:
            if leader:
                self.inflight.pop(digest,None)
                if future is not None and not future.done():
                    future.set_result(None)

    async def close(self):
        if self.closed:
            return
        self.closed = True
        await self.queue.close()
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks,return_exceptions=True)
        self.cache.clear()
        self.seen.clear()


def advertise():
    # Extend the current menu publishers; never create a competing publisher.
    parent = __package__.rsplit('.',1)[0]
    # Consolidation loads its lightweight menu module later during startup.
    # Make the descriptions available before its first menu publication.
    import importlib
    if (Path(__file__).parents[1]/'behanc_consolidated'/'menus.py').is_file():
        importlib.import_module(parent+'.behanc_consolidated.menus')
    handlers = sys.modules.get(parent+'.handlers')
    common = getattr(handlers,'COMMON',None)
    if isinstance(common,list):
        common[:] = [row for row in common if row[0]!='tts']
        common.append(('tts',DESCRIPTION))
    for suffix in ('behanc_v62864.runtime','behanc_consolidated.menus'):
        module = sys.modules.get(parent+'.'+suffix)
        if module and hasattr(module,'PUBLIC'):
            module.PUBLIC = frozenset(module.PUBLIC)|{'tts'}
    for suffix in ('behanc_v62862.commands','behanc_consolidated.menus'):
        module = sys.modules.get(parent+'.'+suffix)
        descriptions = getattr(module,'DESCRIPTIONS',None)
        if isinstance(descriptions,dict):
            descriptions['tts'] = DESCRIPTION
        english = getattr(module,'ENGLISH',None)
        if isinstance(english,dict):
            english['tts'] = 'Read the replied text aloud'
    module = sys.modules.get(parent+'.final_core_v62775.menus')
    if module and hasattr(module,'MEMBER'):
        module.MEMBER = tuple(dict.fromkeys((*module.MEMBER,'tts')))
        if isinstance(getattr(module,'DESCRIPTIONS',None),dict):
            module.DESCRIPTIONS['tts'] = ('Read the replied text aloud',DESCRIPTION)


def install(app,service):
    if getattr(service,'behanc_tts',None):
        return service.behanc_tts
    runtime = Runtime(app,service)
    for group,handlers in list(app.handlers.items()):
        for handler in list(handlers):
            commands = set(getattr(handler,'commands',()))
            if 'tts' in commands:
                remaining = commands-{'tts'}
                if remaining:
                    handler.commands = frozenset(remaining)
                else:
                    app.remove_handler(handler,group)
    group = GROUP
    while group in app.handlers:
        group += 1
    app.add_handler(CommandHandler('tts',runtime.handle,block=True),group=group)
    service.behanc_tts = runtime
    advertise()
    return runtime


async def close(service):
    runtime = getattr(service,'behanc_tts',None)
    if runtime:
        await runtime.close()
