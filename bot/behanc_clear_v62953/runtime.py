"""Owner-only /clear in DM or an approved group, no extra polling or monitor."""
from __future__ import annotations
import asyncio
import logging
from pathlib import Path
import shutil
import time
from telegram import Update
from telegram.ext import ApplicationHandlerStop, TypeHandler
from .cleaner import plan, remove

LOG=logging.getLogger('behanc.clear53')

async def _loop_lag_ms():
    samples=[]
    for _ in range(3):
        start=time.monotonic()
        await asyncio.sleep(0.055)
        samples.append(max(0.0, (time.monotonic()-start-0.055)*1000))
    return round(sum(samples)/len(samples),1)


class Controller:
    def __init__(self, upgrade):
        self.upgrade=upgrade
        self.r=upgrade.r
        self.app=self.r.app
        self.bot=self.r.bot
        self.root=Path(self.r.s.config.data_dir).resolve().parent
        self.owner=int(self.r.owner)
        self._lock=asyncio.Lock()
        self._last_run=0.0

    def active(self):
        state=self.r.s
        music=getattr(state,'music',None)
        screen=getattr(state,'screen',None)
        converter=getattr(self.upgrade,'behanc_str29',None)
        return bool(getattr(music,'current',None) or getattr(screen,'busy',False)
                    or getattr(converter,'jobs',None))

    async def route(self, update, context):
        msg=getattr(update,'message',None)
        chat=getattr(update,'effective_chat',None)
        actor=getattr(update,'effective_user',None)
        if not msg or not chat or not isinstance(getattr(msg,'text',None),str):return
        token=msg.text.split(maxsplit=1)[0].casefold()
        command, at, destination=token.partition('@')
        if command!='/clear':return
        username=getattr(self.bot,'username',None)
        if at and (not username or destination!=str(username).lstrip('@').casefold()):return
        # Refuse silently for non-owner, unapproved groups and channels.
        if not actor or int(actor.id)!=self.owner:raise ApplicationHandlerStop
        if chat.type not in ('private','group','supergroup'):raise ApplicationHandlerStop
        if chat.type!='private' and not self.r.allowed(chat.id):raise ApplicationHandlerStop
        try:
            await self.run(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('CLEAR53 transport/error type=%s',type(exc).__name__)
        raise ApplicationHandlerStop

    async def run(self, msg):
        if self._lock.locked():
            await msg.reply_text('Limpeza já em execução.')
            return
        if time.monotonic()-self._last_run<120:
            await msg.reply_text('Aguarde antes de executar novamente.')
            return
        async with self._lock:
            self._last_run=time.monotonic()
            progress=await msg.reply_text('0%')
            last_update=time.monotonic()
            async def stage(value):
                nonlocal last_update
                # Telegram edits are rate-limited; the displayed percentage is honest,
                # and short runs do not manufacture pauses or flood Bot API.
                if value!=100 and time.monotonic()-last_update<1.1:return
                try:
                    await progress.edit_text(str(value)+'%')
                except Exception:
                    LOG.debug('Progress message could not be edited',exc_info=False)
                last_update=time.monotonic()
            try:
                before_lag=await _loop_lag_ms()
                await stage(25)
                before_free=shutil.disk_usage(self.root).free
                candidates=await asyncio.to_thread(plan,self.root)
                await stage(50)
                active=self.active()
                result=await asyncio.to_thread(remove,self.root,candidates,media_active=active)
                await stage(75)
                after_free=shutil.disk_usage(self.root).free
                after_lag=await _loop_lag_ms()
                await stage(100)
                released=max(0, after_free-before_free)
                kb=released/1024
                message=(f'Liberados: {kb:.1f} KB\n'
                         f'Latência do loop antes: {before_lag:.1f} ms\n'
                         f'Latência do loop depois: {after_lag:.1f} ms\n'
                         f'Temporários removidos: {result["removed"]}')
                if active: message+='\nLimpeza de mídia adiada: reprodução/conversão ativa.'
                if result['skipped'] or result['failed']:
                    message+=f'\nIgnorados: {result["skipped"]}; falhas: {result["failed"]}'
                await msg.reply_text(message)
                LOG.info('CLEAR53 completed files=%d freed_kb=%.1f skipped=%d failed=%d',
                         result['removed'],kb,result['skipped'],result['failed'])
            except asyncio.CancelledError:
                raise
            except (OSError,RuntimeError,ValueError) as exc:
                LOG.warning('CLEAR53 failed type=%s',type(exc).__name__)
                await msg.reply_text('Limpeza interrompida. Consulte o diagnóstico local.')


def install(upgrade):
    if getattr(upgrade,'_clear_62953',None) is not None:
        return upgrade._clear_62953
    manager=Controller(upgrade)
    handler=TypeHandler(Update,manager.route)
    # One handler; no independent process, polling loop, background job or worker.
    manager.app.add_handler(handler,group=-2_000_100)
    manager.r.wrap_handler(handler)
    upgrade._clear_62953=manager
    LOG.info('CLEAR53 handler registered')
    return manager
