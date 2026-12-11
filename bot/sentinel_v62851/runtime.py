"""Integrated PTB moderation. Own queue, case journal and history cursor."""
from __future__ import annotations
import asyncio
from datetime import datetime, timedelta, timezone
import html
import json
import logging
import os
import re
from pathlib import Path
import secrets
import shutil
import time

from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, Forbidden, RetryAfter, NetworkError
from telegram.ext import CommandHandler, MessageHandler, CallbackQueryHandler, filters
from .policy import Policy, Verdict, snapshot, normalize, host
from .store import Store, DEFAULTS

LOG=logging.getLogger('behanc.sentinel')
COMMANDS=('guard','rules','scan','sweep','case','locks','free','vault','probe')
ADMIN=('administrator','creator','owner')
VERSION='6.28.52'
FILTERS=tuple(k for k,v in DEFAULTS.items() if isinstance(v,bool))


def esc(value): return html.escape(str(value))


def seconds(exc):
    value=getattr(exc,'retry_after',0)
    if hasattr(value,'total_seconds'): value=value.total_seconds()
    return max(0,float(value or 0))


def original_link(chat, mid):
    raw=str(chat)
    return f'https://t.me/c/{raw[4:]}/{mid}' if raw.startswith('-100') else ''


def status_name(value):return str(getattr(value,'value',value))


class VaultAccessError(PermissionError):
    def __init__(self,stage,message,retry_after=0):
        self.stage=stage
        self.retry_after=retry_after
        super().__init__(message)


def safe_api_error(exc):
    if not isinstance(exc,(BadRequest,Forbidden)):
        return type(exc).__name__
    value=str(exc)
    value=re.sub(r'\b\d{6,}:[A-Za-z0-9_-]{20,}\b','[redacted]',value)
    value=re.sub(r'(api\.telegram\.org/(?:file/)?bot)[^/\s]+',r'\1[redacted]',value,flags=re.I)
    return value[:240]


def delivery_error(exc):
    if isinstance(exc,RetryAfter):return f'Telegram rate limit; wait {int(seconds(exc))+1}s.'
    if isinstance(exc,Forbidden):return 'Bot has no access. Add the BEHANC bot as a channel administrator.'
    if isinstance(exc,BadRequest):
        raw=str(exc).lower()
        if 'chat not found' in raw:return 'Channel not found. Check the full -100 ID and add the BEHANC bot as administrator.'
        if any(x in raw for x in ('right','administrator','not enough')):
            return 'Channel permission denied. Grant the bot identified by /vault check permission to publish.'
        return 'Telegram rejected the request (BadRequest). Check the channel ID and bot permissions.'
    if isinstance(exc,NetworkError):return 'Telegram connection failed (delivery may be uncertain if a send was started).'
    if isinstance(exc,(ValueError,PermissionError)):return str(exc)
    return 'Channel operation failed: '+type(exc).__name__


def guard_card(cfg,rules,notice=''):
    enabled=', '.join(k for k in FILTERS if cfg[k]) or 'none'
    admin=cfg['notify_name'] or (str(cfg['notify_id']) if cfg['notify_id'] else 'group owner · automatic')
    lines=[f'<b>Guard · {esc(cfg["mode"])}</b>']
    if notice:lines.append(esc(notice))
    lines.extend((f'Admin: <code>{esc(admin)}</code>',
        f'Channel: <code>{cfg["vault"] or "not configured"}</code>',
        f'Filters: {esc(enabled)}',f'Notices: {esc(cfg.get("notice","off"))}',f'Risk: {esc(cfg["risk"])} · Rules: {len(rules)}',
        '/vault · /case · /probe'))
    return '\n'.join(lines)


class Sentinel:
    def __init__(self, app, service):
        self.app,self.s=app,service
        self.store=Store(Path(service.config.data_dir)/'sentinel_v62851'/'moderation.sqlite3')
        self.policy=Policy()
        self.command_lock=asyncio.Lock()
        self.task=None
        self.pending=set()
        self.opened=False
        self.stopping=False
        self.cache={}
        self.admin_cache={}
        self.bot_due=0
        self.rpc_due=0
        self.report_due=0
        self.expiry_due=0
        self.last_delete=0
        self.health='starting'
        self.error=''
        self.command_handlers=[]
        self.vault_lock=asyncio.Lock()
        self.vault_due=0
        self.admin_requests={}
        self.report_lock=asyncio.Lock()
        self.rpc_task=None
        self.delete_lock=asyncio.Lock()

    def allowed(self, chat):
        # Same single-group boundary as the authenticated companion account.
        configured=getattr(getattr(self.s,'voice',None),'cfg',None)
        cid=int(getattr(configured,'chat_id',0) or os.getenv('VOICE_CHAT_ID','0') or 0)
        return cid<0 and int(chat)==cid

    async def start(self):
        if self.opened: return
        await self.store.open()
        self.opened=True
        self.stopping=False
        self.task=asyncio.create_task(self.run(),name='behanc_sentinel51')

    async def close(self):
        self.stopping=True
        if self.task:
            # Never propagate cancellation into VoiceProcessDriver._rpc: that
            # existing method terminates the worker when canceled.
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
            self.task=None
        if self.admin_requests:
            await asyncio.gather(*tuple(self.admin_requests.values()),return_exceptions=True)
        if self.pending:
            await asyncio.gather(*tuple(self.pending),return_exceptions=True)
        if self.opened:
            await self.store.close()
            self.opened=False

    async def config(self, chat, fresh=False):
        now=time.monotonic()
        entry=self.cache.get(chat)
        if fresh or not entry or entry[0]<now:
            entry=(now+3,await self.store.cfg(chat),await self.store.rules(chat))
            self.cache[chat]=entry
        return entry[1],entry[2]

    async def set_config(self, chat, **patch):
        cfg=await self.store.configure(chat,**patch)
        self.cache.pop(chat,None)
        return cfg

    async def admin(self, chat, uid, *, fresh=False):
        key=(chat,uid)
        if not fresh and key in self.admin_cache and self.admin_cache[key][0]>time.monotonic():
            return self.admin_cache[key][1]
        # Coalesce concurrent lookups, without caching an authorization error.
        task=self.admin_requests.get(key)
        if task is None:
            async def fetch():
                async with asyncio.timeout(9):
                    return await self.s.bot.get_chat_member(chat,uid,read_timeout=5,connect_timeout=5,pool_timeout=3)
            task=asyncio.create_task(fetch())
            self.admin_requests[key]=task
            def done(future):
                if self.admin_requests.get(key) is future:self.admin_requests.pop(key,None)
                if not future.cancelled():future.exception()
            task.add_done_callback(done)
        member=await asyncio.shield(task)
        allowed=str(getattr(member.status,'value',member.status)) in ADMIN
        if len(self.admin_cache)>512:self.admin_cache.clear()
        self.admin_cache[key]=(time.monotonic()+15,allowed)
        return allowed

    async def authorize(self, update):
        chat,user,msg=update.effective_chat,update.effective_user,update.effective_message
        if not self.opened or not chat or not user or not msg or not self.allowed(chat.id):
            return False
        if getattr(msg,'sender_chat',None): return False
        return await self.admin(chat.id,user.id,fresh=True)

    async def rpc(self, op, **args):
        voice=getattr(self.s,'voice',None)
        driver=getattr(voice,'driver',None)
        lock=getattr(driver,'_request_lock',None)
        if (not driver or not getattr(driver,'alive',False) or not hasattr(driver,'_rpc')
                or (lock and lock.locked()) or time.time()<self.rpc_due
                or (self.rpc_task is not None and not self.rpc_task.done())):
            raise RuntimeError('Companion busy or unavailable; existing call has priority.')
        task=asyncio.create_task(driver._rpc(op,chat_id=voice.cfg.chat_id,**args))
        self.rpc_task=task
        self.pending.add(task)
        def consume(done):
            self.pending.discard(done)
            if not done.cancelled():done.exception()
        task.add_done_callback(consume)
        try:
            result=await asyncio.wait_for(asyncio.shield(task),timeout=10)
        except TimeoutError:
            self.rpc_due=max(self.rpc_due,time.time()+30)
            if op=='be51_delete':
                raise TimeoutError('Companion deletion outcome uncertain; call worker preserved.') from None
            raise RuntimeError('Companion response pending; call worker was preserved.') from None
        if not isinstance(result,dict) or not result.get('ok'):
            delay=int((result or {}).get('retry_after',0)) if isinstance(result,dict) else 0
            self.rpc_due=max(self.rpc_due,time.time()+max(5,delay))
            error=(result or {}).get('error','UnsupportedWorker') if isinstance(result,dict) else 'UnsupportedWorker'
            if op=='be51_delete' and error=='TimeoutError':
                raise TimeoutError('Companion deletion outcome uncertain.')
            raise RuntimeError('Companion: '+error)
        return result

    async def observe(self, update, context):
        if not self.opened or self.stopping: return
        msg=update.effective_message
        chat=update.effective_chat
        if not msg or not chat or not self.allowed(chat.id): return
        try:
            cfg,rules=await self.config(chat.id)
            if cfg['mode']=='off': return
            item=snapshot(msg)
            if item['bot'] or item['sender_chat']: return
            await self.store.record(chat.id,item)
            pinned=getattr(msg,'pinned_message',None)
            if pinned:
                await self.store.execute('UPDATE messages SET pinned=1 WHERE chat=? AND mid=?',(chat.id,pinned.message_id))
            # Edited text invalidates earlier queued decisions, even if now clean.
            await self.store.execute("UPDATE cases SET state='superseded' WHERE chat=? AND mid=? AND digest<>? AND state IN ('queued','review','held')",
                                     (chat.id,item['mid'],item['digest']))
            verdict=self.policy.evaluate(chat.id,item,cfg,rules,live=getattr(update,'edited_message',None) is None)
            invited=bool(item['event'] and cfg['bots'] and any(u.is_bot for u in (getattr(msg,'new_chat_members',()) or ())))
            # The common path has no Telegram API I/O. Admin status is needed
            # only before a potential moderation action, never for clean text.
            if verdict.action=='allow' and not invited:return
            if item['uid'] and await self.admin(chat.id,item['uid']): return
            if invited:await self.remove_invited_bots(msg,cfg)
            if verdict.action!='allow':
                await self.store.case(chat.id,item,verdict,original_link(chat.id,item['mid']),queue=cfg['mode']=='on')
        except Exception as exc:
            self.error=type(exc).__name__
            LOG.warning('Sentinel observation: %s',type(exc).__name__)

    async def remove_invited_bots(self, msg, cfg):
        # Only bots actually invited by a non-admin actor are kicked. The inviter
        # is never banned. Unknown actors, approved IDs and administrators pass.
        if cfg['mode']!='on' or time.time()<self.bot_due: return
        _,rules=await self.config(msg.chat.id)
        allowed={r['value'] for r in rules if r['kind']=='user'}
        for user in getattr(msg,'new_chat_members',()) or ():
            if not user.is_bot or user.id==self.s.bot.id or str(user.id) in allowed: continue
            if await self.admin(msg.chat.id,user.id): continue
            try:
                await self.s.bot.ban_chat_member(msg.chat.id,user.id,until_date=datetime.now(timezone.utc)+timedelta(minutes=1))
            except RetryAfter as exc:
                self.bot_due=time.time()+seconds(exc)+1
                break
            except Exception as exc:
                self.error='Bot removal: '+type(exc).__name__

    async def run(self):
        self.health='running'
        async def cycle(label, steps, interval):
            while not self.stopping:
                for step in steps:
                    try:await step()
                    except Exception as exc:
                        self.error=label+': '+type(exc).__name__
                        LOG.warning('Sentinel %s: %s',label,type(exc).__name__)
                await asyncio.sleep(interval)
        workers=[]
        try:
            # Separate bounded tasks; still one authenticated companion RPC at
            # a time. A failed channel or history page cannot stall live cases.
            for label,steps,interval in (
                ('actions',(self.delete_case,),.7),
                ('history',(self.sweep_tick,self.scan_tick),1.0),
                ('vault',(self.archive_pending,self.expire),2.0),
                ('notices',(self.reports,),2.0)):
                workers.append(asyncio.create_task(cycle(label,steps,interval),name='sentinel52_'+label))
            await asyncio.gather(*workers)
        finally:
            for task in workers:task.cancel()
            await asyncio.gather(*workers,return_exceptions=True)
            self.health='stopped'

    async def vault_state(self,chat):
        row=await self.store.query('SELECT value FROM meta WHERE key=?',('vault511:'+str(chat),),one=True)
        return json.loads(row['value']) if row else {}

    async def save_vault_state(self,chat,**patch):
        state=await self.vault_state(chat)
        state.update(patch)
        state['updated']=time.time()
        await self.store.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',
            ('vault511:'+str(chat),json.dumps(state,ensure_ascii=True)))
        return state

    async def validate_vault(self,cid,actor=None):
        try:
            vault=await self.s.bot.get_chat(cid,read_timeout=8)
        except Exception as exc:
            raise self.vault_failure(cid,'get_chat',exc,actor) from None
        actual=int(getattr(vault,'id',cid))
        if actual!=cid:raise self.vault_failure(cid,'channel_identity',ValueError(f'Telegram returned a different channel ID: {actual}'),actor)
        if status_name(vault.type)!='channel' or getattr(vault,'username',None):
            raise self.vault_failure(cid,'channel_type',ValueError('Use a separate private channel, without a public username.'),actor)
        duration=getattr(vault,'message_auto_delete_time',0) or 0
        ttl=int(duration.total_seconds() if hasattr(duration,'total_seconds') else duration)
        if not 0<ttl<=86400:
            value=f'{ttl}s' if ttl else 'disabled or not reported by Telegram'
            raise self.vault_failure(cid,'retention',ValueError('Channel auto-delete: '+value+'. In the Telegram channel settings, enable Auto-Delete: 1 day, then run /vault check again. This check is retention, not a missing read-messages permission.'),actor)
        try:
            me=await self.s.bot.get_chat_member(cid,self.s.bot.id,read_timeout=8)
        except Exception as exc:
            raise self.vault_failure(cid,'bot_membership',exc,actor) from None
        if status_name(me.status) not in ADMIN or not getattr(me,'can_post_messages',False):
            reason=f'Bot channel status: {status_name(me.status)}; can_post_messages={bool(getattr(me,"can_post_messages",False))}. Grant this bot channel administrator rights to publish.'
            raise self.vault_failure(cid,'bot_permissions',PermissionError(reason),actor)
        if actor is not None:
            try:
                member=await self.s.bot.get_chat_member(cid,actor,read_timeout=8)
            except Exception as exc:
                raise self.vault_failure(cid,'operator_membership',exc,actor) from None
            if status_name(member.status) not in ADMIN:
                raise self.vault_failure(cid,'operator_permissions',PermissionError(f'You must also administer this private channel. User {actor} has channel status {status_name(member.status)}.'),actor)
        return vault

    def bot_label(self):
        username=getattr(self.s.bot,'username',None)
        return (('@'+username) if isinstance(username,str) and username else 'username unavailable')+f' · ID {self.s.bot.id}'

    def vault_failure(self,cid,stage,exc,actor=None):
        if isinstance(exc,VaultAccessError):return exc
        reason=str(exc) if isinstance(exc,(ValueError,PermissionError)) else delivery_error(exc)
        if isinstance(exc,(BadRequest,Forbidden)):
            reason={
                'get_chat':'Bot API could not resolve this channel. Check its full ID and add the bot identified below as administrator.',
                'bot_membership':'Could not verify the membership of the bot identified below in this channel.',
                'operator_membership':'Could not verify this operator in the channel; check the operator ID below.',
                'send_message':'Telegram rejected publishing to this channel with the bot identified below.',
            }.get(stage,reason)
        lines=[f'Stage: {stage}',f'Bot: {self.bot_label()}',f'Channel ID: {cid}']
        if actor is not None:lines.append(f'Operator ID: {actor}')
        lines.append(reason)
        if isinstance(exc,(BadRequest,Forbidden)):
            lines.append('Telegram: '+safe_api_error(exc))
        return VaultAccessError(stage,'\n'.join(lines),seconds(exc))

    def forwarded_channel(self,msg):
        replied=getattr(msg,'reply_to_message',None)
        origin=getattr(replied,'forward_origin',None)
        source=getattr(origin,'chat',None) if status_name(getattr(origin,'type',''))=='channel' else None
        if source is None:source=getattr(replied,'forward_from_chat',None)
        if source is None or status_name(getattr(source,'type',''))!='channel':
            raise ValueError('Forward a neutral channel post to this group, then reply to it with /vault bind. If forwarding is disabled, use the full -100 channel ID.')
        return int(source.id)

    async def vault_check(self,chat,cid,actor):
        lines=['<b>Vault · Check</b>',f'Bot: <code>{esc(self.bot_label())}</code>',f'Operator ID: <code>{actor}</code>',f'Channel ID: <code>{cid}</code>']
        if time.time()<self.bot_due:
            return '\n'.join(lines)+f'\nTelegram cooldown: {int(self.bot_due-time.time())+1}s. No channel API call was made.'
        try:
            target=await self.validate_vault(cid,actor)
        except Exception as exc:
            if seconds(exc)>0:self.bot_due=time.time()+seconds(exc)+1
            reason=delivery_error(exc)
            await self.save_vault_state(chat,check_channel=cid,error=reason,check_stage=getattr(exc,'stage','unknown'),retry_at=max(self.bot_due,time.time()+60))
            return '\n'.join(lines)+'\n'+esc(reason)+'\nNo configuration or message was changed.'
        await self.save_vault_state(chat,check_channel=cid,check_stage='ready',error='',retry_at=0)
        return '\n'.join(lines)+f'\nChannel: {esc(getattr(target,"title",None) or "private")}\nAccess and publish permission: verified\nRetention: verified\n/vault test sends the delivery probe.'

    async def vault_test(self,chat,cid,actor):
        if time.time()<self.bot_due:raise RuntimeError(f'Telegram cooldown: {int(self.bot_due-time.time())+1}s remaining.')
        try:
            vault=await self.validate_vault(cid,actor)
            sent=await self.s.bot.send_message(cid,
                '<b>Vault · Test received</b>\nBEHANC bot delivery confirmed.\n'
                f'Group: <code>{chat}</code>\nNative auto-delete: enabled.\n'
                'Moderation cases will be posted here; commands are not copied.',
                parse_mode='HTML',protect_content=True,disable_web_page_preview=True,
                read_timeout=8,write_timeout=8)
        except Exception as exc:
            if seconds(exc)>0:self.bot_due=time.time()+seconds(exc)+1
            exc=self.vault_failure(cid,'send_message',exc,actor)
            reason=delivery_error(exc)
            await self.save_vault_state(chat,test_channel=cid,test_error=reason,
                test_ok=False,retry_at=time.time()+max(60,seconds(exc)+1))
            raise RuntimeError(reason+' Configuration was not changed.') from None
        await self.save_vault_state(chat,channel=cid,test_channel=cid,test_mid=sent.message_id,
            test_ok=True,test_error='',error='',retry_at=0)
        return vault,sent

    async def vault_status(self,chat,cfg,notice=''):
        state=await self.vault_state(chat)
        counts=await self.store.query('''SELECT
          COALESCE(SUM(CASE WHEN vault_mid=0 AND expires>? AND state NOT IN ('allowed','superseded') THEN 1 ELSE 0 END),0) pending,
          COALESCE(SUM(CASE WHEN vault_mid>0 AND expires>? THEN 1 ELSE 0 END),0) delivered,
          COALESCE(SUM(CASE WHEN vault_mid=-1 AND expires>? THEN 1 ELSE 0 END),0) uncertain
          FROM cases WHERE chat=?''',(time.time(),time.time(),time.time(),chat),one=True)
        lines=['<b>Vault · Status</b>']
        if notice:lines.append(esc(notice))
        lines.extend((f'Bot: <code>{esc(self.bot_label())}</code>',f'Channel: <code>{cfg["vault"] or "not configured"}</code>',
            f'Cases: {counts["delivered"]} delivered · {counts["pending"]} pending · {counts["uncertain"]} uncertain',
            'Content: moderation cases only · native retention ≤ 24h'))
        if state.get('test_mid'):
            lines.append(f'Last successful test: <code>{state.get("channel")}/{state["test_mid"]}</code>')
        reason=state.get('test_error') or state.get('error')
        if state.get('test_error') and state.get('test_channel')!=cfg['vault']:
            lines.append(f'Failed test target: <code>{state.get("test_channel")}</code> · current configuration unchanged')
        if reason:lines.append('Error: '+esc(reason))
        elif not cfg['vault']:lines.append('Set the channel with /vault -100CHANNEL_ID')
        elif not counts['pending'] and not counts['delivered']:
            lines.append('No moderation cases yet. /vault test sends a diagnostic message.')
        remaining=int(max(0,max(state.get('retry_at',0),self.bot_due)-time.time()))
        if remaining:lines.append(f'Retry in: {remaining}s')
        lines.append('/vault check · /vault test · /vault retry · /case list')
        return '\n'.join(lines)

    async def archive_pending(self,force=False,chat=None):
        now=time.time()
        if now<self.bot_due or not force and now<self.vault_due:return 0
        self.vault_due=now+15
        voice_cfg=getattr(getattr(self.s,'voice',None),'cfg',None)
        cid=chat or int(getattr(voice_cfg,'chat_id',0) or 0)
        if not self.allowed(cid):return 0
        cfg,_=await self.config(cid)
        if not cfg['vault'] or cfg['mode']=='off':return 0
        rows=await self.store.query("SELECT * FROM cases WHERE chat=? AND vault_mid=0 AND expires>? AND state NOT IN ('allowed','superseded') ORDER BY id LIMIT 5",(cid,now))
        sent=0
        for row in rows:
            if time.time()<self.bot_due:break
            if await self.archive(row,cfg):sent+=1
        return sent

    async def archive(self,case,cfg):
        # Both the background loop and /vault retry use this method. Re-read the
        # marker under a single lock to prevent duplicate confirmed deliveries.
        async with self.vault_lock:
            current=await self.store.query('SELECT * FROM cases WHERE id=?',(case['id'],),one=True)
            if not current or not cfg['vault'] or current['vault_mid'] or current['expires']<=time.time():return False
            state=await self.vault_state(current['chat'])
            if time.time()<max(self.bot_due,state.get('retry_at',0)):return False
            try:
                await self.validate_vault(cfg['vault'])
            except Exception as exc:
                if seconds(exc)>0:self.bot_due=time.time()+seconds(exc)+1
                reason=delivery_error(exc)
                await self.store.execute('UPDATE cases SET error=? WHERE id=?',('Vault: '+reason,current['id']))
                await self.save_vault_state(current['chat'],error=reason,retry_at=time.time()+max(60,seconds(exc)+1))
                return False
            await self.store.execute('UPDATE cases SET vault_chat=?,vault_mid=-1 WHERE id=?',(cfg['vault'],current['id']))
            try:
                sent=await self.s.bot.send_message(cfg['vault'],
                    f"<b>Case · {current['id']}</b>\nGroup: <code>{current['chat']}</code> · Message: <code>{current['mid']}</code>\n"
                    f"Author: <code>{current['uid']}</code>\nReason: {esc(current['reason'])}\n"
                    f"<pre>{esc(current['content'][:1500])}</pre>\nExpires: {datetime.fromtimestamp(current['expires'],timezone.utc).isoformat()}",
                    parse_mode='HTML',disable_web_page_preview=True,protect_content=True,read_timeout=8,write_timeout=8)
            except Exception as exc:
                certain=isinstance(exc,(RetryAfter,BadRequest,Forbidden))
                if isinstance(exc,RetryAfter):self.bot_due=time.time()+seconds(exc)+1
                reason=delivery_error(self.vault_failure(cfg['vault'],'send_message',exc))
                if not certain:reason+=' No automatic resend of uncertain delivery.'
                await self.store.execute('UPDATE cases SET vault_mid=?,error=? WHERE id=?',
                    (0 if certain else -1,'Vault: '+reason,current['id']))
                await self.save_vault_state(current['chat'],error=reason,retry_at=time.time()+max(60,seconds(exc)+1))
                return False
            url=original_link(cfg['vault'],sent.message_id)
            await self.store.execute("UPDATE cases SET vault_mid=?,vault_url=?,error=CASE WHEN error LIKE 'Vault%' THEN '' ELSE error END WHERE id=?",
                (sent.message_id,url,current['id']))
            patch=dict(channel=cfg['vault'],error='',retry_at=0)
            if state.get('test_channel')==cfg['vault']:patch['test_error']=''
            await self.save_vault_state(current['chat'],**patch)
            return True

    async def delete_case(self):
        async with self.delete_lock:
            return await self._delete_case()

    async def _delete_case(self):
        now=time.time()
        if now<self.bot_due or now-self.last_delete<1: return
        case=await self.store.query("SELECT * FROM cases WHERE state='queued' AND due<=? ORDER BY source DESC,ts,mid LIMIT 1",(now,),one=True)
        if not case:return
        cfg,_=await self.config(case['chat'])
        if not self.allowed(case['chat']) or cfg['mode']!='on': return
        if case['source']=='history' and now-self.last_delete<cfg['pace']:return
        if case['source']=='history':
            count=await self.store.query('SELECT count(*) n FROM removals WHERE chat=? AND at>?',(case['chat'],now-3600),one=True)
            if count['n']>=cfg['hourly']:
                await self.store.execute('UPDATE cases SET due=? WHERE id=?',(now+60,case['id']));return
        item=await self.store.query('SELECT * FROM messages WHERE chat=? AND mid=?',(case['chat'],case['mid']),one=True)
        if not item or item['digest']!=case['digest'] or item['pinned'] or item['service'] and case['reason']!='events filter':
            await self.store.execute("UPDATE cases SET state='superseded' WHERE id=?",(case['id'],));return
        if case['uid'] and await self.admin(case['chat'],case['uid'],fresh=True):
            await self.store.execute("UPDATE cases SET state='protected' WHERE id=?",(case['id'],));return
        # Evidence text was committed to our independent journal by observe().
        # The archive worker delivers it separately; channel API latency must
        # not block live removal or consume a group publication slot.
        if time.time()<self.bot_due:
            await self.store.execute('UPDATE cases SET due=? WHERE id=?',(self.bot_due,case['id']));return
        # The permission lookup awaited network I/O: an edit or a manual
        # dismissal may have invalidated the original decision in that time.
        if not await self.store.claim_case(case['id'],time.time()):return
        self.last_delete=time.time()
        try:
            if now-case['ts']<47*3600:
                await self.s.bot.delete_message(case['chat'],case['mid'])
                state='deleted'
            else:
                result=await self.rpc('be51_delete',mid=case['mid'],mode='spam',digest=case['digest'])
                state=result['result']
        except RetryAfter as exc:
            self.bot_due=now+seconds(exc)+1
            await self.store.execute("UPDATE cases SET state='queued',due=? WHERE id=?",(self.bot_due,case['id']));return
        except BadRequest as exc:
            state='missing' if 'not found' in str(exc).lower() else 'failed'
        except Forbidden:
            state='failed'
        except (NetworkError,TimeoutError):
            state='uncertain'
        except RuntimeError:
            await self.store.execute("UPDATE cases SET state='queued',due=?,attempts=attempts+1,error='Companion unavailable' WHERE id=?",(max(now+30,self.rpc_due),case['id']));return
        await self.store.execute('UPDATE cases SET state=?,updated=? WHERE id=?',(state,now,case['id']))
        if state in ('deleted','missing'):
            await self.store.gone(case['chat'],case['mid'])
            if case['source']=='history':
                await self.store.execute('UPDATE sweeps SET deleted=deleted+?,missing=missing+? WHERE chat=? AND mode=?',
                    (state=='deleted',state=='missing',case['chat'],'spam'))
        if state=='deleted':
            await self.store.execute('INSERT OR IGNORE INTO removals VALUES (?,?,?)',(case['chat'],case['mid'],now))
            if cfg['auto_mute'] and case['uid']:
                await self.maybe_mute(case['chat'],case['uid'])

    async def scan_tick(self):
        now=time.time()
        if now<self.rpc_due:return
        row=await self.store.query("SELECT * FROM scans WHERE state='running' AND due<=? LIMIT 1",(now,),one=True)
        if not row or not self.allowed(row['chat']):return
        if shutil.disk_usage(self.store.path.parent).free<128*1024*1024:
            await self.store.execute("UPDATE scans SET state='paused',error='Less than 128 MiB free; scan paused' WHERE chat=?",(row['chat'],));return
        try:
            result=await self.rpc('be51_history',cursor=row['cursor'])
            cfg,rules=await self.config(row['chat'])
            for item in result['items']:
                if item['ts']>row['started']:continue
                verdict=self.policy.evaluate(row['chat'],item,cfg,rules)
                item['risk']=verdict.reason if verdict.action!='allow' else ''
                await self.store.record(row['chat'],item)
                if verdict.action!='allow' and not item['service'] and not item['pinned']:
                    await self.store.case(row['chat'],item,verdict,original_link(row['chat'],item['mid']),queue=False,source='history')
            done=result['complete']
            if not done and result['cursor']>=row['cursor']>0:
                raise RuntimeError('History cursor did not advance')
            await self.store.execute('UPDATE scans SET state=?,cursor=?,pages=pages+1,seen=seen+?,due=?,error=? WHERE chat=?',
                ('complete' if done else 'running',result['cursor'],len(result['items']),now+5,'',row['chat']))
        except Exception as exc:
            await self.store.execute('UPDATE scans SET due=?,error=? WHERE chat=?',(max(now+30,self.rpc_due),str(exc)[:140],row['chat']))

    async def sweep_tick(self):
        async with self.delete_lock:
            return await self._sweep_tick()

    async def _sweep_tick(self):
        now=time.time()
        if now<self.rpc_due:return
        row=await self.store.query("SELECT * FROM sweeps WHERE state='running' AND due<=? LIMIT 1",(now,),one=True)
        if not row or not self.allowed(row['chat']):return
        cfg,_=await self.config(row['chat'])
        if cfg['mode']!='on':return
        if now-self.last_delete<cfg['pace']:return
        count=await self.store.query('SELECT count(*) n FROM removals WHERE chat=? AND at>?',(row['chat'],now-3600),one=True)
        if count['n']>=cfg['hourly']:
            await self.store.execute("UPDATE sweeps SET due=?,error='Hourly budget reached' WHERE chat=?",(now+60,row['chat']));return
        if row['mode']=='spam':
            # Only deterministic delete decisions or explicit admin approval.
            target=await self.store.query("SELECT * FROM cases WHERE chat=? AND state='review' AND action='delete' ORDER BY ts,mid LIMIT 1",(row['chat'],),one=True)
            if target:
                await self.store.execute("UPDATE cases SET state='queued' WHERE id=?",(target['id'],))
                await self.store.execute('UPDATE sweeps SET due=? WHERE chat=?',(now+cfg['pace'],row['chat']))
                return
        else:
            target=await self.store.query('''SELECT * FROM messages WHERE chat=? AND gone=0
              AND pinned=0 AND service=0 AND ts<? AND (ts>? OR (ts=? AND mid>?))
              ORDER BY ts,mid LIMIT 1''',
              (row['chat'],now-cfg['age'],row['cursor_ts'],row['cursor_ts'],row['cursor_mid']),one=True)
        if not target:
            await self.store.execute("UPDATE sweeps SET state='complete',error='' WHERE chat=?",(row['chat'],));return
        mid=target.get('mid')
        try:
            result=await self.rpc('be51_delete',mid=mid,mode='all',keep=cfg['keep'],age=cfg['age'])
            state=result['result']
            self.last_delete=now
            if state=='forbidden':
                await self.store.execute("UPDATE sweeps SET state='paused',error='Companion requires delete permission' WHERE chat=?",(row['chat'],));return
            if state in ('deleted','missing'):
                await self.store.gone(row['chat'],mid)
                if state=='deleted':await self.store.execute('INSERT OR IGNORE INTO removals VALUES (?,?,?)',(row['chat'],mid,now))
            await self.store.execute('UPDATE sweeps SET cursor_ts=?,cursor_mid=?,deleted=deleted+?,missing=missing+?,due=?,error=? WHERE chat=?',
                (target['ts'],mid,state=='deleted',state=='missing',now+cfg['pace'],state if state not in ('deleted','missing') else '',row['chat']))
        except TimeoutError:
            await self.store.execute("UPDATE sweeps SET state='paused',error='Deletion outcome uncertain; inspect and rescan before resuming' WHERE chat=?",(row['chat'],))
        except Exception as exc:
            await self.store.execute('UPDATE sweeps SET due=?,error=? WHERE chat=?',(max(now+30,self.rpc_due),str(exc)[:140],row['chat']))

    async def reports(self):
        now=time.time()
        if self.report_lock.locked() or now<max(self.report_due,self.bot_due):return
        async with self.report_lock:
            self.report_due=now+15
            voice_cfg=getattr(getattr(self.s,'voice',None),'cfg',None)
            chat=int(getattr(voice_cfg,'chat_id',0) or 0)
            if not self.allowed(chat):return
            cfg,_=await self.config(chat)
            if cfg['mode']=='off':return
            if cfg.get('notice','off')=='off':
                # Quiet by default, including installations upgraded from v51.
                await self.store.execute("UPDATE cases SET reported=2 WHERE chat=? AND reported=0 AND state NOT IN ('queued','deleting','superseded')",(chat,))
                return
            key='notice52:'+str(chat)
            marker=await self.store.query('SELECT value FROM meta WHERE key=?',(key,),one=True)
            if marker and now<float(marker['value']):return
            rows=await self.store.reserve_notices(chat,now)
            if not rows:return
            # Persist before the network request: restarts cannot flood the group.
            await self.store.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',(key,str(now+300)))
            self.report_due=now+300
            tag=''
            if cfg['notify_id']:
                try:
                    if await self.admin(chat,cfg['notify_id']):
                        tag=f'<a href="tg://user?id={cfg["notify_id"]}">{esc(cfg["notify_name"] or "Admin")}</a>'
                except Exception:__import__('bot.behanc_v62862.reporting', fromlist=('swallowed',)).swallowed('bot/sentinel_v62851/runtime.py:635')
            else:
                try:
                    admins=await self.s.bot.get_chat_administrators(chat,read_timeout=5,connect_timeout=5,pool_timeout=3)
                    owner=next((member.user for member in admins if status_name(member.status) in ('creator','owner')),None)
                    if owner:
                        label='@'+owner.username if owner.username else 'Admin'
                        tag=f'<a href="tg://user?id={owner.id}">{esc(label)}</a>'
                except Exception:__import__('bot.behanc_v62862.reporting', fromlist=('swallowed',)).swallowed('bot/sentinel_v62851/runtime.py:643')
            lines=[f'<b>Guard · {len(rows)} cases</b>']
            if tag:lines.append(tag)
            for case in rows:
                # Cloud delivery is independent. No extra archive/API calls here.
                url=case['vault_url']
                ref=f'<a href="{esc(url)}">Evidence</a>' if url else f'/case {case["id"]}'
                lines.append(f'#{case["id"]} · {esc(case["state"])} · {ref}')
            ids=[r['id'] for r in rows]
            try:
                sent=await self.s.bot.send_message(chat,'\n'.join(lines),parse_mode='HTML',disable_web_page_preview=True,
                    disable_notification=True,read_timeout=8,write_timeout=8)
            except RetryAfter as exc:
                self.bot_due=time.time()+seconds(exc)+1
                await self.store.finish_notices(ids,'rejected')
            except (BadRequest,Forbidden):
                await self.store.finish_notices(ids,'rejected')
            except Exception:
                # A network timeout may have happened after Telegram accepted
                # the message. Never turn that uncertainty into repeated pings.
                await self.store.finish_notices(ids,'uncertain')
                self.error='Notice delivery uncertain; not automatically replayed'
            else:
                await self.store.finish_notices(ids,'confirmed',sent.message_id)

    async def expire(self):
        now=time.time()
        if now<self.expiry_due:return
        self.expiry_due=now+60
        await self.store.execute("UPDATE cases SET content='' WHERE expires<=? AND content<>''",(now,))
        if now>=self.bot_due:
            rows=await self.store.query('SELECT id,vault_chat,vault_mid FROM cases WHERE expires<=? AND vault_mid>0 LIMIT 10',(now,))
            for row in rows:
                try:
                    await self.s.bot.delete_message(row['vault_chat'],row['vault_mid'])
                except RetryAfter as exc:
                    self.bot_due=now+seconds(exc)+1;break
                except BadRequest as exc:
                    if 'not found' not in str(exc).lower():
                        await self.store.execute("UPDATE cases SET error='Cloud expiry pending: deletion rejected' WHERE id=?",(row['id'],));continue
                except Exception:
                    await self.store.execute("UPDATE cases SET error='Cloud expiry pending: check /probe' WHERE id=?",(row['id'],));continue
                await self.store.execute("UPDATE cases SET vault_mid=0,vault_url='',vault_chat=0 WHERE id=?",(row['id'],))
        await self.store.execute('DELETE FROM removals WHERE at<?',(now-86400,))
        await self.store.execute('DELETE FROM messages WHERE gone=1 AND ts<?',(now-30*86400,))
        await self.store.execute('DELETE FROM plans WHERE expires<?',(now,))
        # Remove old closed metadata; pending expiry failures remain inspectable.
        await self.store.execute("DELETE FROM cases WHERE expires<? AND vault_mid=0 AND state NOT IN ('queued','deleting','review')",(now-30*86400,))
        await self.store.execute('DELETE FROM notices52 WHERE case_id NOT IN (SELECT id FROM cases)')
        await self.store.query('PRAGMA wal_checkpoint(PASSIVE)')

    async def maybe_mute(self, chat, uid):
        rows=await self.store.query("SELECT count(*) n FROM cases WHERE chat=? AND uid=? AND state='deleted' AND updated>?",(chat,uid,time.time()-300),one=True)
        if rows['n']<3:return
        member=await self.s.bot.get_chat_member(chat,uid)
        if str(getattr(member.status,'value',member.status))!='member':return
        original=(await self.s.bot.get_chat(chat)).permissions
        if original is None:return
        until=datetime.now(timezone.utc)+timedelta(minutes=5)
        await self.s.bot.restrict_chat_member(chat,uid,ChatPermissions(can_send_messages=False),until_date=until,use_independent_chat_permissions=True)
        current=await self.s.bot.get_chat_member(chat,uid)
        perms={k:v for k,v in current.to_dict().items() if k.startswith('can_')}
        signature=json.dumps(perms,sort_keys=True)
        await self.store.execute('INSERT OR REPLACE INTO restrictions VALUES (?,?,?,?,?,?)',
            (chat,uid,json.dumps(original.to_dict()),until.timestamp(),signature,'active'))

    async def command(self, update, context):
        if not await self.authorize(update):return
        if self.command_lock.locked():
            return await self.reply(update,'Guard · Busy\nA settings operation is still running. Retry shortly.')
        async with self.command_lock:
            try:
                await self.handle(update,context)
            except (ValueError,PermissionError,RuntimeError) as exc:
                await self.reply(update,'Guard · '+str(exc))
            except (BadRequest,Forbidden):
                await self.reply(update,'Guard · Telegram rejected the request. Check administrator permissions.')

    async def reply(self, update, text, markup=None):
        return await self.s.bot.send_message(update.effective_chat.id,text,parse_mode='HTML',
            disable_web_page_preview=True,reply_markup=markup,read_timeout=8,write_timeout=8)

    async def handle(self, update, context):
        msg,chat,user=update.effective_message,update.effective_chat,update.effective_user
        name=msg.text.split()[0].split('@')[0][1:].lower()
        args=list(context.args or [])
        cfg,rules=await self.config(chat.id,fresh=True)
        if name=='guard':
            notice=''
            if args:
                flag=args[0].lower()
                if flag in ('on','off','watch'):
                    if len(args)!=1:raise ValueError('Use /guard on|off|watch')
                    cfg=await self.set_config(chat.id,mode=flag)
                    notice='Saved · mode: '+flag
                elif flag=='admin':
                    if len(args)==1:
                        notice='Administrator · '+(cfg['notify_name'] or str(cfg['notify_id'] or 'automatic group owner'))
                    elif len(args)==2:
                        admins=await self.s.bot.get_chat_administrators(chat.id)
                        raw=args[1].lstrip('@').casefold()
                        target=next((m.user for m in admins if str(m.user.id)==raw or m.user.username and m.user.username.casefold()==raw),None)
                        if not target:raise ValueError('Choose the @username or numeric ID of a current group administrator.')
                        label='@'+target.username if target.username else str(target.id)
                        cfg=await self.set_config(chat.id,notify_id=target.id,notify_name=label)
                        notice='Saved · administrator: '+label
                    else:raise ValueError('Use /guard admin @username or /guard admin USER_ID')
                elif flag=='risk':
                    if len(args)==1:notice='Risk: '+cfg['risk']
                    else:
                        if len(args)!=2 or args[1] not in ('off','review','strict'):raise ValueError('Use /guard risk off|review|strict')
                        cfg=await self.set_config(chat.id,risk=args[1])
                        notice='Saved · risk: '+args[1]
                elif flag=='notice':
                    if len(args)==1:notice='Notices · '+cfg.get('notice','off')
                    else:
                        if len(args)!=2 or args[1] not in ('off','digest'):raise ValueError('Use /guard notice off|digest')
                        # Do not replay the old backlog when notices are enabled.
                        await self.store.execute('UPDATE cases SET reported=2 WHERE chat=? AND reported=0',(chat.id,))
                        cfg=await self.set_config(chat.id,notice=args[1])
                        notice='Saved · notices: '+args[1]+(' · at most one digest / 5 min' if args[1]=='digest' else '')
                elif flag=='flood' and len(args)==3:
                    n,s=map(int,args[1:])
                    if not 3<=n<=50 or not 3<=s<=120:raise ValueError('Flood range: 3–50 messages / 3–120 seconds')
                    cfg=await self.set_config(chat.id,flood_n=n,flood_s=s,flood=True)
                    notice=f'Saved · flood: {n} messages / {s}s'
                elif flag in DEFAULTS and isinstance(DEFAULTS[flag],bool):
                    if len(args)==1:notice=flag+': '+('on' if cfg[flag] else 'off')
                    else:
                        if len(args)!=2 or args[1] not in ('on','off'):raise ValueError('Use /guard '+flag+' on|off')
                        cfg=await self.set_config(chat.id,**{flag:args[1]=='on'})
                        notice='Saved · '+flag+': '+args[1]
                else:raise ValueError('Unknown setting. See COMMANDS.md')
            cfg,rules=await self.config(chat.id,fresh=True)
            buttons=InlineKeyboardMarkup([[InlineKeyboardButton(v.title(),callback_data='be51:'+v) for v in ('on','watch','off')]])
            return await self.reply(update,guard_card(cfg,rules,notice),buttons)
        if name=='rules':
            if not args or args[0]=='list':
                page=int(args[1]) if len(args)>1 else 1
                if page<1:raise ValueError('Page must be positive')
                lines=[f'{esc(r["kind"])} · <code>{esc(r["value"][:90])}</code>' for r in rules[(page-1)*15:page*15]]
                return await self.reply(update,f'<b>Rules · {page}/{max(1,(len(rules)+14)//15)}</b>\n'+('\n'.join(lines) or 'Empty')+'\n/rules word add PHRASE\n/rules domain add example.com\n/rules allow add example.com\n/rules user add ID')
            if len(args)<3 or args[0] not in ('word','domain','allow','user') or args[1] not in ('add','drop'):
                raise ValueError('Use /rules word|domain|allow|user add|drop VALUE')
            kind,action=args[:2];value=' '.join(args[2:])
            if kind in ('domain','allow'):
                value=host(value)
                if not value or '.' not in value or '/' in value:raise ValueError('Invalid domain')
            elif kind=='user':
                if not value.isdecimal() or int(value)<=0:raise ValueError('Use a numeric user ID')
            else:
                value=normalize(value)
                if not 2<=len(value)<=160:raise ValueError('Phrase length: 2–160')
            if action=='add':
                if len(rules)>=500:raise ValueError('Rule limit reached (500)')
                await self.store.execute('INSERT OR IGNORE INTO rules VALUES (?,?,?)',(chat.id,kind,value))
            else:
                await self.store.execute('DELETE FROM rules WHERE chat=? AND kind=? AND value=?',(chat.id,kind,value))
                await self.store.execute("UPDATE cases SET state='held' WHERE chat=? AND reason=? AND state IN ('queued','review')",(chat.id,kind+' rule'))
            self.cache.pop(chat.id,None)
            return await self.reply(update,'Rules · Updated')
        if name=='vault':
            if not args or args==['status']:
                return await self.reply(update,await self.vault_status(chat.id,cfg))
            if args[0]=='check':
                if len(args)==1:
                    state=await self.vault_state(chat.id)
                    cid=cfg['vault'] or state.get('test_channel',0)
                    if not cid:raise ValueError('Use /vault check -100CHANNEL_ID or reply to a forwarded channel post with /vault bind.')
                elif len(args)==2 and args[1].lstrip('-').isdigit():cid=int(args[1])
                else:raise ValueError('Use /vault check or /vault check -100CHANNEL_ID')
                if not str(cid).startswith('-100') or cid==chat.id:raise ValueError('Use a separate private channel ID, beginning with -100.')
                return await self.reply(update,await self.vault_check(chat.id,cid,user.id))
            if args==['off']:
                await self.set_config(chat.id,vault=0)
                return await self.reply(update,'Vault · Disabled. Existing evidence still expires.')
            if args==['retry']:
                if not cfg['vault']:raise ValueError('Configure a private channel first with /vault -100CHANNEL_ID')
                if time.time()<self.bot_due:
                    return await self.reply(update,await self.vault_status(chat.id,cfg,'Telegram cooldown active; retry was deferred.'))
                await self.save_vault_state(chat.id,error='',test_error='',retry_at=0)
                sent=await self.archive_pending(force=True,chat=chat.id)
                return await self.reply(update,await self.vault_status(chat.id,cfg,f'Retry · {sent} confirmed deliveries (up to 5 cases).'))
            if args==['bind']:
                cid=self.forwarded_channel(msg)
                if cid==chat.id:raise ValueError('Use a separate private channel for evidence.')
            elif args==['test']:
                if not cfg['vault']:raise ValueError('Configure a private channel first with /vault -100CHANNEL_ID')
                cid=cfg['vault']
            elif len(args)==1 and args[0].lstrip('-').isdigit():
                cid=int(args[0])
                if not str(cid).startswith('-100') or cid==chat.id:raise ValueError('Use the full -100 ID of a separate private channel.')
            else:raise ValueError('Use /vault -100CHANNEL_ID | bind | check | test | retry | status | off')
            try:
                target,sent=await self.vault_test(chat.id,cid,user.id)
            except RuntimeError as exc:
                return await self.reply(update,'<b>Vault · Failed</b>\n'+esc(str(exc)))
            if args!=['test']:
                cfg=await self.set_config(chat.id,vault=cid)
                self.vault_due=0
            url=original_link(cid,sent.message_id)
            notice=f'Confirmed · {getattr(target,"title",None) or "private channel"} · test #{sent.message_id}'
            return await self.reply(update,await self.vault_status(chat.id,cfg,notice)+
                f'\n<a href="{esc(url)}">Open diagnostic message</a>')
        if name=='scan':
            action=args[0] if args else 'status'
            if action=='start':
                await self.rpc('be51_probe')
                previous=await self.store.query('SELECT * FROM scans WHERE chat=?',(chat.id,),one=True)
                if previous and previous['state'] in ('paused','running'):
                    await self.store.execute("UPDATE scans SET state='running',error='' WHERE chat=?",(chat.id,))
                else:
                    await self.store.execute("INSERT OR REPLACE INTO scans(chat,state,started) VALUES (?,'running',?)",(chat.id,time.time()))
            elif action=='stop':await self.store.execute("UPDATE scans SET state='paused' WHERE chat=?",(chat.id,))
            elif action!='status':raise ValueError('Use /scan start|stop|status')
            state=await self.store.query('SELECT * FROM scans WHERE chat=?',(chat.id,),one=True)
            return await self.reply(update,'<b>Scan</b>\n'+(f'{esc(state["state"])} · {state["seen"]} observed · {state["pages"]} pages\n{esc(state["error"])}' if state else 'Not started')+'\nIndexing never increments /gc, /msg or XP.')
        if name=='sweep':
            return await self.sweep_command(update,args,cfg)
        if name=='case':
            if not args or args[0]=='list':
                rows=await self.store.query('SELECT id,state,reason FROM cases WHERE chat=? ORDER BY id DESC LIMIT 15',(chat.id,))
                return await self.reply(update,'<b>Cases</b>\n'+('\n'.join(f'#{r["id"]} · {esc(r["state"])} · {esc(r["reason"])}' for r in rows) or 'Empty'))
            action=args[0] if args[0] in ('remove','allow','retry') else 'show'
            raw=args[1] if action!='show' and len(args)>1 else args[0]
            if not raw.isdecimal():raise ValueError('Use /case ID or /case remove|allow|retry ID')
            row=await self.store.query('SELECT * FROM cases WHERE chat=? AND id=?',(chat.id,int(raw)),one=True)
            if not row:raise ValueError('Case not found')
            if action in ('remove','retry'):
                if row['state'] in ('deleted','missing','deleting','superseded'):raise ValueError('Case cannot be queued in this state')
                await self.store.execute("UPDATE cases SET state='queued',action='delete',due=0,reported=0 WHERE id=?",(row['id'],))
                return await self.reply(update,'Case · Queued')
            if action=='allow':
                await self.store.execute("UPDATE cases SET state='allowed',reported=1 WHERE id=?",(row['id'],))
                return await self.reply(update,'Case · Allowed')
            # Never repost harmful text into the public group.
            ref=f'<a href="{esc(row["vault_url"])}">Private evidence</a>' if row['vault_url'] and row['expires']>time.time() else 'Evidence unavailable or expired'
            return await self.reply(update,f'<b>Case · {row["id"]}</b>\n{esc(row["state"])} · {esc(row["reason"])}\n{ref}\nOriginal ID: <code>{row["mid"]}</code>\n{esc(row["error"])}')
        if name in ('locks','free'):
            target=getattr(getattr(msg,'reply_to_message',None),'from_user',None)
            if not target:raise ValueError('Reply to a message from the target member.')
            member=await self.s.bot.get_chat_member(chat.id,target.id)
            if name=='locks':
                return await self.reply(update,f'<b>Locks</b>\nUser: <code>{target.id}</code>\nStatus: {esc(member.status)}\nUntil: {esc(getattr(member,"until_date",None) or "—")}\n/free while replying lifts the restriction within group defaults.')
            row=await self.store.query('SELECT * FROM restrictions WHERE chat=? AND uid=?',(chat.id,target.id),one=True)
            if str(member.status) in ('kicked','banned'):
                await self.s.bot.unban_chat_member(chat.id,target.id,only_if_banned=True)
                return await self.reply(update,'Free · Unbanned. The member may rejoin.')
            if str(member.status)!='restricted':raise ValueError('Member has no current restriction.')
            chatinfo=await self.s.bot.get_chat(chat.id)
            defaults=chatinfo.permissions.to_dict() if chatinfo.permissions else {}
            if not defaults:raise ValueError('Group permissions unavailable; nothing changed.')
            if not row or row['state']!='active':
                await self.s.bot.restrict_chat_member(chat.id,target.id,ChatPermissions(**defaults),use_independent_chat_permissions=True)
                return await self.reply(update,'Free · Restored to current group permissions')
            current={k:v for k,v in member.to_dict().items() if k.startswith('can_')}
            until=getattr(member,'until_date',None)
            if json.dumps(current,sort_keys=True)!=row['signature'] or not until or abs(until.timestamp()-row['until'])>3:
                raise ValueError('Restriction changed outside Sentinel; inspect with /locks.')
            old=json.loads(row['permissions'])
            restored={k:bool(v and defaults.get(k,False)) for k,v in old.items() if k.startswith('can_')}
            await self.s.bot.restrict_chat_member(chat.id,target.id,ChatPermissions(**restored),use_independent_chat_permissions=True)
            await self.store.execute("UPDATE restrictions SET state='released' WHERE chat=? AND uid=?",(chat.id,target.id))
            return await self.reply(update,'Free · Restored within group defaults')
        if name=='probe':
            me=await self.s.bot.get_chat_member(chat.id,self.s.bot.id)
            try:
                remote=await self.rpc('be51_probe')
                companion=f'ID {remote["account_id"]} · delete: {remote["can_delete"]}'
            except Exception as exc:companion=esc(str(exc))
            pending=await self.store.query('SELECT count(*) n FROM cases WHERE expires<=? AND vault_mid!=0',(time.time(),),one=True)
            limiter=getattr(self.s.bot,'rate_limiter',None)
            perf=json.dumps(limiter.diagnostics(),ensure_ascii=True) if hasattr(limiter,'diagnostics') else 'transport metrics unavailable'
            return await self.reply(update,f'<b>Probe · Sentinel {VERSION}</b>\nTransport: <code>{esc(perf)}</code>\nNotices: {esc(cfg.get("notice","off"))}\nBot: <code>{esc(self.bot_label())}</code>\nGroup bot status: {esc(status_name(me.status))}\nWorker: {esc(self.health)}\nBot delete in group: {bool(getattr(me,"can_delete_messages",False))}\nBot restrict in group: {bool(getattr(me,"can_restrict_members",False))}\nCompanion: {companion}\nVault expiry pending: {pending["n"]}\n{esc(self.error)}\n'+await self.vault_status(chat.id,cfg))

    async def sweep_command(self, update, args, cfg):
        chat,user=update.effective_chat.id,update.effective_user.id
        action=args[0] if args else 'status'
        if action=='stop':
            await self.store.execute("UPDATE sweeps SET state='paused' WHERE chat=?",(chat,))
            await self.store.execute("UPDATE cases SET state='held' WHERE chat=? AND state='queued' AND source='history'",(chat,))
            await self.store.execute('DELETE FROM plans WHERE chat=?',(chat,))
            return await self.reply(update,'Sweep · Paused\nLive moderation continues on new messages.')
        if action in ('pace','keep','limit'):
            if len(args)!=2:raise ValueError('Use /sweep '+action+' NUMBER')
            value=int(args[1]);low,high=(5,60) if action=='pace' else (100,1000) if action=='keep' else (20,720)
            if not low<=value<=high:raise ValueError(f'Allowed range: {low}–{high}')
            await self.set_config(chat,**{'hourly' if action=='limit' else action:value})
            return await self.reply(update,'Sweep · Updated')
        if action in ('spam','all'):
            if cfg['mode']!='on':raise ValueError('Use /guard on before starting a sweep')
            scan=await self.store.query('SELECT * FROM scans WHERE chat=?',(chat,),one=True)
            if not scan or scan['state']!='complete':raise ValueError('Complete /scan start before historical deletion')
            if len(args)==1:
                token=secrets.token_hex(4)
                await self.store.execute('INSERT OR REPLACE INTO plans VALUES (?,?,?,?,?)',(chat,token,user,action,time.time()+300))
                count=await self.store.query('SELECT count(*) n FROM messages WHERE chat=? AND gone=0',(chat,),one=True)
                return await self.reply(update,f'<b>Sweep · Preview</b>\nMode: {action} · Indexed: {count["n"]}\nOldest first · {cfg["pace"]}s/message · {cfg["hourly"]}/hour\nKeep latest {cfg["keep"]} + last 24h in all mode; pinned/service protected.\nConfirm within 5m: <code>/sweep {action} {token}</code>')
            plan=await self.store.query('SELECT * FROM plans WHERE chat=?',(chat,),one=True)
            if len(args)!=2 or not plan or plan['expires']<time.time() or plan['uid']!=user or plan['mode']!=action or not secrets.compare_digest(plan['token'],args[1]):
                raise ValueError('Expired or invalid preview. Run /sweep '+action)
            remote=await self.rpc('be51_probe')
            if not remote['can_delete']:raise PermissionError('Give the companion account delete-message permission.')
            await self.store.execute('DELETE FROM plans WHERE chat=?',(chat,))
            await self.store.execute("INSERT OR REPLACE INTO sweeps(chat,state,mode) VALUES (?,'running',?)",(chat,action))
            return await self.reply(update,'Sweep · Running\n/sweep stop pauses the queue.')
        if action!='status':raise ValueError('Use /sweep spam|all|stop|status|pace|keep|limit')
        row=await self.store.query('SELECT * FROM sweeps WHERE chat=?',(chat,),one=True)
        return await self.reply(update,'<b>Sweep</b>\n'+(f'{esc(row["state"])} · {esc(row["mode"])}\nDeleted: {row["deleted"]} · Missing: {row["missing"]}\n{esc(row["error"])}' if row else 'Not started'))

    async def callback(self, update, context):
        query=update.callback_query
        if not query or not query.message:return
        if not await self.authorize(update):
            await query.answer('Administrators only.',show_alert=True);return
        mode=query.data.split(':',1)[-1]
        if mode not in ('on','off','watch'):return
        async with self.command_lock:
            cfg=await self.set_config(query.message.chat.id,mode=mode)
            _,rules=await self.config(query.message.chat.id,fresh=True)
        await query.answer('Guard · '+mode)
        await query.edit_message_text(guard_card(cfg,rules,'Saved · mode: '+mode),parse_mode='HTML')


def install(app, service):
    if getattr(service,'sentinel51',None):return service.sentinel51
    sentinel=Sentinel(app,service)
    # Run after existing observers. Never raise ApplicationHandlerStop; existing
    # accounting and content handlers retain their exact order and behavior.
    group=max([10,*list(app.handlers)])+1
    for name in COMMANDS:
        handler=CommandHandler(name,sentinel.command)
        app.add_handler(handler,group=group)
        sentinel.command_handlers.append(handler)
    app.add_handler(CallbackQueryHandler(sentinel.callback,pattern=r'^be51:'),group=group)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS,sentinel.observe),group=group+1)
    # Append metadata without replacing existing /help lists or BotFather menus.
    from .. import handlers
    for name in COMMANDS:
        if not any(row[0]==name for row in handlers.OWNER_ONLY):
            handlers.OWNER_ONLY.append((name,'Sentinel moderation · administrators'))
    service.sentinel51=sentinel
    return sentinel
