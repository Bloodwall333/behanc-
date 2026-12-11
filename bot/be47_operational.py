"""BEHANC ops v6.28.47. Conservative incident filtering & temporary media guardian.
No separate polling, XP database, media transport or API credentials.
"""
from __future__ import annotations
import asyncio
from datetime import datetime, timezone
import functools
import html
import inspect
import json
import logging
import os
from pathlib import Path
import re
import time

LOG = logging.getLogger('media_guard.ops47')
SEVERE = {'syntax', 'storage_closed', 'native', 'counter', 'stall', 'install'}
DEDUPE_SECONDS = 24 * 3600
MIN_SEND_GAP = 6 * 3600


def _atomic(path: Path, obj: dict):
    from .incident_core_v62842 import atomic
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or path.parent.is_symlink(): raise OSError('Unsafe ops state')
    atomic(path, (json.dumps(obj, ensure_ascii=True, sort_keys=True)+'\n').encode())


def _defaults():
    return {'schema':47, 'enabled':True, 'reported':{}, 'last_sent':0.0, 'suppressed':0,
            'retention':{}, 'on_since':0.0}


class Controls:
    def __init__(self, directory):
        self.dir=Path(directory)/'ops47'
        if self.dir.is_symlink(): raise OSError('Ops path symbolic')
        self.dir.mkdir(parents=True,exist_ok=True,mode=0o700)
        os.chmod(self.dir,0o700)
        self.path=self.dir/'settings.json'
        self.lock=asyncio.Lock()
        self.state=_defaults()
        if self.path.is_file():
            loaded=json.loads(self.path.read_text())
            if loaded.get('schema') != 47: raise ValueError('Ops config version unsupported')
            self.state.update({k:loaded[k] for k in self.state if k in loaded})
        self.save()

    def save(self): _atomic(self.path,self.state)
    def set_enabled(self, value):
        self.state['enabled']=bool(value)
        if value:self.state['on_since']=time.time()
        self.save()

    async def sweep(self, data_root: Path, *, dry=False, now=None):
        """Two-pass deletion, 48h retention, only known generated dirs in configured data root."""
        now=now or time.time()
        data_root=Path(data_root)
        if not data_root.is_dir() or data_root.is_symlink():return {'candidates':0,'removed':0,'bytes':0}
        result={'candidates':0,'removed':0,'bytes':0}
        previous=self.state.get('retention',{})
        next_state={}
        allowed=re.compile(r'^(?:music_delivery_|screen_inbox_|link_delivery_)[A-Za-z0-9_-]{4,}$')
        for folder in data_root.iterdir():
            if not allowed.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir(): continue
            try:
                if not folder.resolve().is_relative_to(data_root.resolve()):continue
                st=folder.stat()
                if st.st_mtime>=now-48*3600:continue
                total=0;fresh=False
                for i,p in enumerate(folder.rglob('*')):
                    if i>=5000 or p.is_symlink():fresh=True;break
                    stat=p.stat()
                    if stat.st_mtime>=now-48*3600:fresh=True;break
                    if p.is_file():total+=stat.st_size
                if fresh:continue
                result['candidates']+=1
                key=folder.name
                identity=f'{st.st_dev}:{st.st_ino}:{int(st.st_mtime)}'
                old=previous.get(key)
                if dry:
                    next_state[key]=old or {'identity':identity,'first':now}
                    continue
                if old and old.get('identity')==identity and 1800<=now-float(old.get('first',now))<=7*86400:
                    # Recheck metadata directly before deletion; never follow symbolic links.
                    if folder.stat().st_mtime != st.st_mtime:continue
                    import shutil
                    await asyncio.to_thread(shutil.rmtree,folder)
                    result['removed']+=1;result['bytes']+=total
                else:next_state[key]={'identity':identity,'first':now}
            except (OSError, ValueError, RuntimeError) as exc:
                LOG.debug('Temporary retention skipped %s: %s',folder.name,type(exc).__name__)
        if not dry:
            self.state['retention']=dict(list(next_state.items())[:500]);self.save()
        return result


async def _deliver_guard(reporter, controls, original):
    """Gate report sends; capture and local spool stay active when /logs off."""
    store=reporter.store
    if store is None or not store.pending:return
    async with controls.lock:
        state=controls.state
        if not state['enabled']:return
        now=time.time()
        history={k:float(v) for k,v in state['reported'].items() if now-float(v)<DEDUPE_SECONDS*2}
        # Remove only already-reported fingerprints; no artificial errors.
        changed=False
        for fp,item in list(store.pending.items()):
            if now-history.get(fp,0)<DEDUPE_SECONDS:
                state['suppressed']+=int(item.get('count',1));store.pending.pop(fp,None);changed=True
            elif int(item.get('last_at',now)) < int(state.get('on_since') or 0):
                # do not replay old reports that arrived while notifications were off
                state['suppressed']+=int(item.get('count',1));store.pending.pop(fp,None);changed=True
        # Save only after actual suppression; avoid disk writes every reporter tick.
        if changed:
            await asyncio.to_thread(store.save)
            state['reported']=dict(list(history.items())[-1200:])
            controls.save()
        if not store.pending:return
        worthy={fp for fp,item in store.pending.items() if item.get('cause') in SEVERE or int(item.get('count',1))>=3}
        if not worthy:return
        if now-float(state['last_sent']) < MIN_SEND_GAP:return
        # Do not send low volume code warnings. They remain locally aggregated.
        waiting={fp:store.pending.pop(fp) for fp in list(store.pending) if fp not in worthy}
        before=set(store.pending)
        try:
            await original()
            delivered=before-set(store.pending)
            # uncertain delivery is also throttled to avoid duplicate group noise
            if delivered:
                state['last_sent']=now
                for key in delivered:history[key]=now
                state['reported']=dict(list(history.items())[-1200:])
                controls.save()
        finally:
            for fp,item in waiting.items():
                if fp not in store.pending:store.pending[fp]=item
            await asyncio.to_thread(store.save)


def _caption(owner,user,meta):
    from .incident_core_v62842 import CAUSES
    errors=meta.get('errors',[])
    count=meta.get('observed_errors',0)
    first=errors[0] if errors else {}
    source=first.get('frames',[])
    where=(source[-1].get('file','-')+':'+str(source[-1].get('line','?'))) if source else 'indeterminada'
    kind=str(first.get('cause','code'))
    hint=CAUSES.get(kind,'Verificar localização do incidente.')
    mention=f'<a href="tg://user?id={int(owner)}">Administrador</a>'
    return (f'{mention}\n<b>ville / integridade</b>\n'
            f'Falhas capturadas: <b>{int(count)}</b> · Classes: {int(meta.get("distinct_fingerprints",0))}\n'
            f'Área: <code>{html.escape(str(first.get("component","runtime"))[:65])}</code>\n'
            f'Exceção: <code>{html.escape(str(first.get("error_class","unknown"))[:48])}</code>\n'
            f'Localização: <code>{html.escape(where[:75])}</code>\n'
            f'Causa provável: {html.escape(hint[:170])}\n'
            f'Impacto percentual: não mensurável sem dados de falha/uso.\n'
            f'Ação: investigar a pilha do arquivo anexo e validar o código antes de reiniciar.\n'
            f'Relatório: arquivo técnico anexado.')[:1000]



def install(service,app):
    """Called after v42 integrity observer registration, before app startup."""
    reporter=getattr(service,'integrity42',None)
    if reporter is None or not hasattr(reporter,'flush'):
        raise RuntimeError('Requer núcleo de integridade v42')
    if getattr(service,'ops47',None):return service.ops47
    ctl=Controls(service.config.data_dir)
    previous=reporter.flush
    async def flush_guard():return await _deliver_guard(reporter,ctl,previous)
    reporter.flush=flush_guard
    # Do not wrap error capture. Preserve v42 structured-redaction policy.
    from . import integrity_runtime_v62842 as runtime
    runtime.caption=_caption
    # registration synchronous: no extra update pollers
    from telegram.ext import CommandHandler,ApplicationHandlerStop
    from .incident_core_v62842 import GROUP,owner_from
    async def command(update,context):
        if not update.effective_chat or update.effective_chat.id!=GROUP:return
        user=update.effective_user
        if not user:return
        owner=owner_from(Path(__file__).resolve().parent.parent,os.environ)
        if user.id!=owner:return
        try:
            member=await context.bot.get_chat_member(GROUP,owner,read_timeout=8)
            if member.status not in ('administrator','creator'):return
        except Exception:return
        arg=(context.args[0].lower() if context.args else 'status')
        if arg not in ('on','off','status'):
            message='ville / logs\nUso: /logs on · /logs off · /logs status'
        else:
            async with ctl.lock:
                if arg!='status':ctl.set_enabled(arg=='on')
                state=ctl.state
                message=('ville / logs\nEnvio ao grupo: '+('on' if state['enabled'] else 'off')+
                         '\nRepetições suprimidas: '+str(state['suppressed'])+'\nCaptura local: ativa')
        await context.bot.send_message(GROUP,message)
        raise ApplicationHandlerStop
    app.add_handler(CommandHandler('logs',command),group=-7)
    service.ops47=ctl
    async def maintenance():
        try:
            await asyncio.sleep(1800)
            while True:
                try:
                    result=await ctl.sweep(service.config.data_dir)
                    if result['removed']:LOG.info('Own temporary files cleaned: %s bytes',result['bytes'])
                except asyncio.CancelledError:raise
                except Exception as exc:LOG.warning('Own temporary cleanup issue %s',type(exc).__name__)
                await asyncio.sleep(3600)
        except asyncio.CancelledError:raise
    task=asyncio.create_task(maintenance(),name='be47-owned-temp-maintenance')
    ctl.task=task
    old_close=reporter.close
    async def close_47():
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        await old_close()
    reporter.close=close_47
    return ctl
