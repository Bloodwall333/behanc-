"""/errors and /erros: admin-only, conflict-resilient, bounded diagnostics.

Always sends a result (including an explicit empty-data result). Does not leak
raw application logs, prompt text, authentication material or other chat IDs.
"""
from __future__ import annotations
import asyncio
from collections import Counter, deque
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
from telegram.ext import ApplicationHandlerStop, CommandHandler
from ..behanc_maintenance.delivery import send_with_recovery

LOG = logging.getLogger('behanc.errors')
COMMANDS = frozenset({'errors', 'erros'})
RELEVANT = re.compile(r'\b(?:WARNING|ERROR|CRITICAL|SLOW|Traceback|exception|event=failed|provider_failed|admission_failed)\b', re.I)
MODULE = re.compile(r'\|\s*(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\s*\|\s*([\w.]{1,72})\s*\|')
SLOW = re.compile(r'\bSLOW\s+(\S{1,56})', re.I)
COMMAND = re.compile(r'(?:\bname=|\bcmd=|\bcommand=)(/[a-z][a-z0-9_]{0,31})\b', re.I)
DATE = re.compile(r'^\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d')
LOG_DIRS = ('logs', 'data/logs', 'log', '')
MAX_BYTES_PER_FILE = 512*1024
MAX_FILES = 8
MAX_ROWS = 280


def owner_ids(service):
    ids=set()
    for obj in (getattr(service, 'config', None), service):
        for key in ('owner_id','admin_id','owner_user_id','sudo_id'):
            val=getattr(obj,key,None)
            if isinstance(val, int) and val>0:
                ids.add(val)
            elif isinstance(val,str) and val.isdecimal():
                ids.add(int(val))
    return ids


async def authorized(update, context, service):
    chat=update.effective_chat
    user=update.effective_user
    if chat is None or user is None:
        return False, False
    if user.id in owner_ids(service):
        return True, True
    if chat.type not in ('group','supergroup'):
        return False, False
    try:
        member=await asyncio.wait_for(context.bot.get_chat_member(chat.id,user.id),timeout=5)
        return member.status in ('administrator','creator','owner'), False
    except asyncio.CancelledError:
        raise
    except Exception:
        return False, False


def _log_paths(root):
    paths=[]
    for name in LOG_DIRS:
        directory=root/name
        if not directory.is_dir() or directory.is_symlink():
            continue
        try:
            for file in directory.iterdir():
                if file.is_file() and not file.is_symlink() and file.suffix.lower() in ('.log', '.txt'):
                    paths.append(file)
        except OSError:
            continue
    result=[]
    for file in paths:
        try:
            st=file.stat()
            if st.st_size:
                result.append((st.st_mtime, file))
        except OSError:
            continue
    return [p for _,p in sorted(result,reverse=True)[:MAX_FILES]]


def _tail_lines(path):
    try:
        with path.open('rb') as stream:
            stream.seek(0,2)
            pos=stream.tell()
            stream.seek(max(0,pos-MAX_BYTES_PER_FILE))
            value=stream.read(MAX_BYTES_PER_FILE)
        if pos>MAX_BYTES_PER_FILE:
            value=value.split(b'\n',1)[-1]
        return value.decode('utf8','replace').splitlines()
    except OSError:
        return []


def _event(line):
    if not RELEVANT.search(line):
        return None
    slow=SLOW.search(line)
    if slow:
        kind='Lentidão'
        module=slow.group(1)
    else:
        if re.search(r'\b(?:ERROR|CRITICAL|Traceback|exception=|event=failed|provider_failed|admission_failed)\b',line,re.I):
            kind='Erro'
        else:
            kind='Aviso'
        match=MODULE.search(line)
        module=match.group(1) if match else 'runtime'
    command=COMMAND.search(line)
    timestamp=line[:19] if DATE.match(line) else None
    return timestamp,kind,module[:56],(command.group(1).lower() if command else None)


def scan(root, chat_id, is_owner, live):
    events=[]
    for path in _log_paths(root):
        for line in _tail_lines(path):
            if not is_owner and str(chat_id) not in line:
                # Unscoped transport warnings may be aggregated safely, but
                # never include an event naming another specific chat.
                if re.search(r'\bchat=-?\d{1,20}\b',line):
                    continue
                if not SLOW.search(line):
                    continue
            item=_event(line)
            if item:
                events.append(item)
    # Non-owner live records only when the chat matches the recorded source.
    for timestamp,kind,module,command,scope_chat in list(live):
        if is_owner or scope_chat==chat_id:
            events.append((timestamp,kind,module,command))
    return events[-MAX_ROWS:]


def format_report(events,scope):
    counters=Counter(row[1] for row in events)
    modules=Counter(row[2] for row in events)
    commands=Counter(row[3] for row in events if row[3])
    out=['BEHANC · Diagnóstico de comandos e handlers',
         'Escopo: '+scope+' | registros recentes disponíveis',
         f'Eventos: {len(events)} · Erros: {counters["Erro"]} · Lentidão: {counters["Lentidão"]} · Avisos: {counters["Aviso"]}']
    if not events:
        out.append('Não foram encontrados eventos nas fontes acessíveis.')
        out.append('A ausência de registros não comprova ausência de falhas.')
    else:
        out.append('Módulos: '+', '.join(f'{name} ({count})' for name,count in modules.most_common(6)))
        if commands:
            out.append('Comandos: '+', '.join(f'{name} ({count})' for name,count in commands.most_common(6)))
        out.append('Últimos registros:')
        out.extend(f'{timestamp or "sem horário"} · {kind} · {module}' for timestamp,kind,module,_ in events[-8:])
    return '\n'.join(out)[:3800]


class EventBuffer(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.items=deque(maxlen=180)
    def emit(self,record):
        try:
            # Persist only derived metadata. Never retain the entire message.
            detail=record.getMessage()
            match=re.search(r'\bchat=(-?\d{1,20})\b',detail)
            scope_chat=int(match.group(1)) if match else None
            command=COMMAND.search(detail)
            self.items.append((datetime.fromtimestamp(record.created,timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
                'Erro' if record.levelno>=logging.ERROR else 'Aviso',
                record.name[:56],command.group(1).lower() if command else None,scope_chat))
        except Exception:
            pass


class Runtime:
    def __init__(self,app,service):
        self.service=service
        self.root=Path(__file__).resolve().parents[2]
        self.events=EventBuffer()
        logging.getLogger().addHandler(self.events)
        self.tasks=set()

    async def handle(self,update,context):
        task=asyncio.create_task(self._reply(update,context),name='behanc_errors_reply')
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        raise ApplicationHandlerStop

    async def _send(self,update,context,text):
        msg=update.effective_message
        person=update.effective_user
        await send_with_recovery(context.bot,'send_message',
            chat_id=msg.chat_id,request_message_id=msg.message_id,
            requester_id=getattr(person,'id',None),
            requester_name=getattr(person,'full_name',''),
            requester_username=getattr(person,'username',None),
            thread_id=getattr(msg,'message_thread_id',None),
            tracker=getattr(self.service,'behanc_delivery_tracker',None),
            text=text)

    async def _reply(self,update,context):
        msg=update.effective_message
        if msg is None:
            return
        try:
            allowed,is_owner=await authorized(update,context,self.service)
            if not allowed:
                await self._send(update,context,'Diagnósticos disponíveis apenas para administradores.')
                return
            events=await asyncio.wait_for(asyncio.to_thread(scan,self.root,msg.chat_id,is_owner,self.events.items),timeout=9)
            report=format_report(events,'global' if is_owner else 'grupo')
            state=[]
            for name,attribute in (('gen','behanc_gen'),('tts','behanc_tts')):
                obj=getattr(self.service,attribute,None)
                queue=getattr(obj,'queue',None)
                if queue is not None:
                    state.append(f'{name}: ativo={int(queue.active)} · aguardando={queue.queued} · concluídos={queue.completed} · falhas={queue.failed}')
            if state:
                report+='\nFilas atuais:\n'+'\n'.join(state)
            await self._send(update,context,report[:4000])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('errors result failed type=%s',type(exc).__name__)
            try:
                await self._send(update,context,'Não foi possível consultar os diagnósticos locais.')
            except Exception:
                pass


def install(app,service):
    current=getattr(service,'behanc_errors62925',None)
    if current is not None:
        return current
    instance=Runtime(app,service)
    earliest=min(app.handlers,default=0)-10
    app.add_handler(CommandHandler(['errors','erros'],instance.handle,block=True),group=earliest)
    service.behanc_errors62925=instance
    LOG.info('errors registered: group=%s aliases=errors,erros',earliest)
    return instance
