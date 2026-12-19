"""BEHANC REP 6.29.10: exact public votes, 12h decay, promotion and rights by 10-point cycles.

Injected into existing v62864 Runtime; the old REP review/response is superseded,
not copied. Never supplies can_restrict_members or can_promote_members as new rights.
"""
from __future__ import annotations

import asyncio
import inspect
import os
import sqlite3
import tempfile
import json
import logging
import math
import re
import time
from datetime import datetime
from types import MethodType

from telegram.ext import CommandHandler, MessageHandler, filters, ApplicationHandlerStop
from .store import Store, day_at
from .reputation import FLAGS, admin, minimal
from ..behanc_v62862.commands import PublicError

LOG=logging.getLogger('behanc.rep101')
DECAY=12*60*60
# Exactly one optional right unlocked at each completed cycle beyond the first.
CYCLES={20:'can_post_stories', 30:'can_delete_messages',40:'can_edit_stories',
        50:'can_pin_messages',60:'can_manage_topics',70:'can_invite_users',
        80:'can_delete_stories',90:'can_manage_video_chats',100:'can_change_info'}
FORBIDDEN={'can_restrict_members','can_promote_members'}
RIGHTS=tuple(dict.fromkeys((*FLAGS,'can_manage_chat')))


def next_cycle(points:int)->int:
    return (max(0,int(points))//10+1)*10


def unlocked(points:int)->set[str]:
    return {flag for n,flag in CYCLES.items() if points>=n}


def snapshot(member)->dict:
    return {flag:bool(getattr(member,flag,False)) for flag in RIGHTS}


def _init(self):
    now=time.time()
    # One-time consistent SQLite backup, before any schema or score migration.
    backup=self.path.with_name('state_before_rep101.sqlite3')
    if backup.is_symlink():raise RuntimeError('rep101 SQLite backup path is a symlink')
    if not backup.exists():
        fd,tmp=tempfile.mkstemp(prefix='.rep101_',suffix='.sqlite3',dir=str(self.path.parent))
        os.close(fd)
        try:
            dest=sqlite3.connect(tmp)
            try:self.db.backup(dest)
            finally:dest.close()
            os.chmod(tmp,0o600)
            os.replace(tmp,backup)
        finally:
            if os.path.exists(tmp):os.unlink(tmp)
    with self.db:
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS rep101_decay(chat INTEGER NOT NULL,user INTEGER NOT NULL,
         at REAL NOT NULL, PRIMARY KEY(chat,user));
        CREATE TABLE IF NOT EXISTS rep101_rights(chat INTEGER NOT NULL,user INTEGER NOT NULL,
         source TEXT NOT NULL,baseline TEXT NOT NULL,last_applied TEXT NOT NULL,
         stage INTEGER NOT NULL,at REAL NOT NULL,PRIMARY KEY(chat,user));
        ''')
        self.db.execute('INSERT OR IGNORE INTO rep101_decay(chat,user,at) SELECT chat,user,? FROM scores',(now,))
        # Previous REP demoted users had to satisfy an obsolete 100-msg/day rule.
        # Reset ONLY those explicitly suspended by the old reputation module.
        rows=self.db.execute("SELECT chat,user FROM grants WHERE state='suspended'").fetchall()
        resets=0
        for row in rows:
            key=(int(row['chat']),int(row['user']))
            self.db.execute('UPDATE scores SET points=0 WHERE chat=? AND user=?',key)
            self.db.execute('INSERT INTO rep101_decay VALUES(?,?,?) ON CONFLICT(chat,user) DO UPDATE SET at=excluded.at',(*key,now))
            self.db.execute('UPDATE grants SET failed_day=?,pending=? WHERE chat=? AND user=?', ('rep101_reset','',*key))
            resets+=1
        # Mark migrated grants so a restart never performs the reset twice.
        self.db.execute("UPDATE grants SET state='rep101_reset' WHERE state='suspended'")
    return resets


def _decay_one(self,chat,user,now=None):
    now=time.time() if now is None else float(now)
    row=self.db.execute('SELECT points FROM scores WHERE chat=? AND user=?',(chat,user)).fetchone()
    if not row:return 0
    points=max(0,int(row['points']))
    row_at=self.db.execute('SELECT at FROM rep101_decay WHERE chat=? AND user=?',(chat,user)).fetchone()
    if row_at is None:
        self.db.execute('INSERT OR IGNORE INTO rep101_decay VALUES(?,?,?)',(chat,user,now))
        return points
    at=float(row_at['at'])
    if now<at:return points
    intervals=int((now-at)//DECAY)
    if intervals>0:
        left=max(0,points-intervals)
        self.db.execute('UPDATE scores SET points=? WHERE chat=? AND user=?',(left,chat,user))
        # No negative debt carries over to future votes, but retain partial time if >0.
        new_at=now if left==0 else at+intervals*DECAY
        self.db.execute('UPDATE rep101_decay SET at=? WHERE chat=? AND user=?',(new_at,chat,user))
        return left
    return points


def _points101(self,chat,user):
    with self.db:return self._decay_one(chat,user)


def _vote101(self,chat,day,giver,target,update_id):
    with self.db:self._decay_one(chat,target)
    # Original insert is atomic and keeps one vote/giver/day + update-id dedup.
    return self._vote(chat,day,giver,target,update_id)


def _all101(self):
    now=time.time()
    with self.db:
        rows=self.db.execute('SELECT chat,user FROM scores').fetchall()
        changed=[]
        for r in rows:
            chat,user=int(r['chat']),int(r['user'])
            old=self._points(chat,user)
            new=self._decay_one(chat,user,now)
            if old!=new:changed.append((chat,user,old,new))
    return changed


def _candidates101(self):
    rows=self.db.execute('''SELECT s.chat,s.user,s.points,g.state AS grant_state
        FROM scores s LEFT JOIN grants g ON s.chat=g.chat AND s.user=g.user
        LEFT JOIN rep101_rights rr ON s.chat=rr.chat AND s.user=rr.user
        WHERE s.points>=10 OR g.state IN ('active','promoting','pending') OR rr.stage>0
        ORDER BY s.chat,s.user''').fetchall()
    return [dict(x) for x in rows]


def _rights101(self,chat,user):
    x=self.db.execute('SELECT * FROM rep101_rights WHERE chat=? AND user=?',(chat,user)).fetchone()
    return dict(x) if x else None


def _save101(self,chat,user,source,baseline,applied,stage):
    with self.db:self.db.execute('''INSERT INTO rep101_rights VALUES(?,?,?,?,?,?,?)
       ON CONFLICT(chat,user) DO UPDATE SET source=excluded.source,
       baseline=excluded.baseline,last_applied=excluded.last_applied,
       stage=excluded.stage,at=excluded.at''',
       (chat,user,source,json.dumps(baseline,sort_keys=True),
        json.dumps(applied,sort_keys=True),stage,time.time()))


def _reset101(self,chat,user):
    with self.db:
        self.db.execute('INSERT INTO scores VALUES(?,?,0) ON CONFLICT(chat,user) DO UPDATE SET points=0',(chat,user))
        self.db.execute('INSERT INTO rep101_decay VALUES(?,?,?) ON CONFLICT(chat,user) DO UPDATE SET at=excluded.at',(chat,user,time.time()))


def _sql_attach():
    for name,method in {'rep101_init':_init,'rep101_points':_points101,'rep101_vote':_vote101,
                        'rep101_all':_all101,'rep101_candidates':_candidates101,
                        'rep101_rights':_rights101,'rep101_save':_save101,'rep101_reset':_reset101}.items():
        setattr(Store,'_'+name,method)
    Store._decay_one=_decay_one


class System:
    def __init__(self,obj):
        self.obj=obj
        self.r=obj.r
        self.bot=obj.r.bot
        self.lock=asyncio.Lock()
        self.last_sweep=0.0
        self.offset=0

    async def self_rights(self,chat):
        member=await self.bot.get_chat_member(chat,self.bot.id)
        return str(member.status)=='creator' or (admin(member) and bool(getattr(member,'can_promote_members',False)))

    async def rpc(self,chat,user,flags,is_anonymous=False):
        params=inspect.signature(self.bot.promote_chat_member).parameters
        kw={k:bool(flags.get(k,False)) for k in RIGHTS}
        kw['is_anonymous']=bool(is_anonymous)
        # Explicit False guarantees no unexpected default powers, incl. ban.
        if not any(x.kind==inspect.Parameter.VAR_KEYWORD for x in params.values()):
            unavailable={k for k,v in kw.items() if v and k not in params}
            if unavailable:
                raise RuntimeError('cannot safely preserve unsupported rights: '+','.join(sorted(unavailable)))
            kw={k:v for k,v in kw.items() if k in params}
        return await self.bot.promote_chat_member(chat,user,**kw)

    async def reconcile(self,chat,user,points,*,check_bot=True):
        """Only writes rights on editable admins; never overwrites manual rights."""
        if not self.r.allowed(chat) or not await self.obj.rep.enabled(chat):return 'disabled'
        async with self.obj.rep.lock(chat,user):
            member=await self.bot.get_chat_member(chat,user)
            state=str(getattr(member,'status',''))
            old=await self.obj.db.call('rep101_rights',chat,user)
            grant=await self.obj.db.call('grant',chat,user)
            rep_grant=bool(grant and grant['state'] in ('active','promoting','pending'))
            rep_owned=bool((old and old['source']=='rep') or
                (rep_grant and getattr(member,'custom_title','')=='rep'))
            if points<10:
                if rep_owned and state=='administrator' and getattr(member,'can_be_edited',False):
                    # A trusted admin's manual intervention overrides REP ownership.
                    if getattr(member,'custom_title','')!='rep':return 'manual override'
                    if old and snapshot(member)!=json.loads(old['last_applied']):return 'rights manually changed'
                    if check_bot and not await self.self_rights(chat):return 'bot lacks promote permission'
                    await self.rpc(chat,user,{})
                    after=await self.bot.get_chat_member(chat,user)
                    if admin(after):return 'demotion not confirmed'
                    await self.obj.db.call('rep101_reset',chat,user)
                    await self.obj.rep.set_state(chat,user,'rep101_reset')
                    return 'reputation administrator removed; points reset'
                if old and old['source']=='manual' and state=='administrator' and getattr(member,'can_be_edited',False):
                    before=json.loads(old['last_applied'])
                    if snapshot(member)!=before:return 'manual rights changed'
                    baseline=json.loads(old['baseline'])
                    if snapshot(member)==baseline:
                        await self.obj.db.call('rep101_save',chat,user,'manual',baseline,baseline,0)
                        return 'existing manual permissions preserved'
                    if check_bot and not await self.self_rights(chat):return 'bot lacks promote permission'
                    title=getattr(member,'custom_title','') or ''
                    await self.rpc(chat,user,baseline, getattr(member,'is_anonymous',False))
                    after=await self.bot.get_chat_member(chat,user)
                    if title and getattr(after,'custom_title','')!=title:
                        await self.bot.set_chat_administrator_custom_title(chat,user,title)
                        after=await self.bot.get_chat_member(chat,user)
                        if getattr(after,'custom_title','')!=title:return 'manual title pending verification'
                    if snapshot(after)!=baseline:return 'permission reduction pending verification'
                    await self.obj.db.call('rep101_save',chat,user,'manual',baseline,baseline,0)
                    return 'reputation permissions withdrawn'
                return 'below first cycle'
            if state=='creator':return 'owner excluded'
            if state not in ('administrator','member'):return 'member unavailable'
            # Recover a previous promotion acknowledged by Telegram but interrupted
            # before the custom title was set. Never claim a manual admin by mistake.
            if (state=='administrator' and not old and grant and
                grant['state']=='promoting' and grant.get('pending')=='promote' and
                not getattr(member,'custom_title','') and minimal(member) and
                getattr(member,'can_be_edited',False)):
                await self.bot.set_chat_administrator_custom_title(chat,user,'rep')
                member=await self.bot.get_chat_member(chat,user)
                if getattr(member,'custom_title',None)!='rep':
                    return 'rep title pending verification'
                rep_owned=True
                await self.obj.rep.set_state(chat,user,'active',day_at())

            if check_bot and not await self.self_rights(chat):return 'bot lacks promote permission'
            if state=='member':
                if grant and grant['state']=='promoting':return 'previous promotion pending verification'
                # Persist intent BEFORE remote promotion; avoid duplicate RPC after timeouts.
                await self.obj.rep.set_state(chat,user,'promoting',day_at(),pending='promote')
                flags={flag:False for flag in RIGHTS}
                flags['can_manage_chat']=True
                try:
                    await self.rpc(chat,user,flags)
                    after=await self.bot.get_chat_member(chat,user)
                    if not admin(after) or not getattr(after,'can_be_edited',False):return 'promotion pending verification'
                    await self.bot.set_chat_administrator_custom_title(chat,user,'rep')
                    after=await self.bot.get_chat_member(chat,user)
                    if getattr(after,'custom_title',None)!='rep':return 'tag pending verification'
                except Exception:
                    LOG.exception('REP promotion uncertain; no automatic retry chat=%s user=%s',chat,user)
                    return 'promotion pending verification'
                member=after
                rep_owned=True
                baseline={flag:(flag=='can_manage_chat') for flag in RIGHTS}
                await self.obj.rep.set_state(chat,user,'active',day_at())
                await self.obj.db.call('rep101_save',chat,user,'rep',baseline,snapshot(member),1)
            elif not getattr(member,'can_be_edited',False):
                return 'existing administrator cannot be edited by bot'
            elif not old:
                if rep_owned:
                    baseline={flag:(flag=='can_manage_chat') for flag in RIGHTS}
                else:
                    baseline=snapshot(member)
                # Never take ownership of rights granted by another administrator.
                await self.obj.db.call('rep101_save',chat,user,'rep' if rep_owned else 'manual',baseline,snapshot(member),1)
            if not old:
                old=await self.obj.db.call('rep101_rights',chat,user)
            source='rep' if rep_owned or old['source']=='rep' else 'manual'
            baseline=json.loads(old['baseline'])
            actual=snapshot(member)
            # Safety: previous manual changes must never be silently clobbered.
            if old['stage']>1 and actual!=json.loads(old['last_applied']):return 'rights changed externally'
            desired={f: bool(baseline.get(f,False) or f in unlocked(points)) for f in RIGHTS}
            desired['can_manage_chat']=True
            for f in FORBIDDEN:
                desired[f]=bool(baseline.get(f,False)) if source=='manual' else False
            current_stage=points//10
            if actual==desired:
                if old['stage']!=current_stage:
                    await self.obj.db.call('rep101_save',chat,user,source,baseline,desired,current_stage)
                return 'cycle current'
            previous_title=getattr(member,'custom_title','') or ''
            await self.rpc(chat,user,desired,getattr(member,'is_anonymous',False))
            after=await self.bot.get_chat_member(chat,user)
            if source=='manual' and previous_title and getattr(after,'custom_title','')!=previous_title:
                # Existing titles belong to staff, never replace with 'rep'.
                await self.bot.set_chat_administrator_custom_title(chat,user,previous_title)
                after=await self.bot.get_chat_member(chat,user)
                if getattr(after,'custom_title','')!=previous_title:
                    return 'manual title pending verification'

            if not admin(after):return 'permissions pending verification'
            # If the API omitted a newer flag, don't claim it was applied.
            if snapshot(after)!=desired:return 'permissions pending verification'
            if source=='rep' and getattr(after,'custom_title','')!='rep':return 'rep title changed externally'
            await self.obj.db.call('rep101_save',chat,user,source,baseline,desired,current_stage)
            return 'permissions updated'

    async def review(self, grant, yesterday):
        # Old 100-messages-per-day policy is deliberately replaced; the rate
        # of reputation decay determines when grants are revoked.
        return None

    async def tick(self, original):
        now=time.monotonic()
        if now-self.last_sweep>=55:
            self.last_sweep=now
            changes=await self.obj.db.call('rep101_all')
            rows=await self.obj.db.call('rep101_candidates')
            # Bounded Telegram API traffic (4 users/interval), round-robin.
            if rows:
                count=min(4,len(rows))
                for j in range(count):
                    row=rows[(self.offset+j)%len(rows)]
                    try:
                        points=await self.obj.db.call('rep101_points',row['chat'],row['user'])
                        await self.reconcile(row['chat'],row['user'],points)
                    except Exception as exc:
                        LOG.warning('REP periodic reconcile deferred chat=%s user=%s %s',row['chat'],row['user'],type(exc).__name__)
                self.offset=(self.offset+count)%len(rows)
        return await original()

    async def bare(self,update,context):
        # Public no-slash commands are intercepted before older staff guards
        # and before the legacy plain-command cloning mechanism.
        msg=getattr(update,'message',None)
        if (not msg or getattr(update,'edited_message',None) or not getattr(msg,'text',None)
                or getattr(msg,'via_bot',None) or getattr(msg,'forward_origin',None)):
            return
        if os.getenv('BEHANC_PLAIN_COMMANDS','0').strip().lower() in ('0','false','off'):
            return
        raw=msg.text.strip()
        if '\n' in raw or len(raw)>120:
            return
        match=re.fullmatch(r'(rep|reps|repstatus)(?:\s+(\S+))?',raw,re.I)
        if not match:return
        from types import SimpleNamespace
        await self.command(update,SimpleNamespace(args=[match.group(2)] if match.group(2) else []))

    async def command(self,update,context):
        msg=update.effective_message; user=update.effective_user;chat=update.effective_chat
        if not (msg and user and chat and chat.type=='supergroup'):
            raise PublicError('reputation requires a supergroup')
        if user.is_bot or getattr(msg,'sender_chat',None):
            raise PublicError('only human members can give reputation')
        if not self.obj.ready:raise PublicError('reputation is starting')
        if not await self.obj.rep.enabled(chat.id):raise PublicError('reputation is paused')
        name=self.r.command_name(update)
        args=list(getattr(context,'args',[]) or [])
        if name=='repstatus':
            target=await self.obj.target(update,args,self_default=True)
            points=await self.obj.db.call('rep101_points',chat.id,target)
            txt=f'{points} rep. {next_cycle(points)-points} more to reach the next cycle.'
            await self.obj.say(update,txt)
            raise ApplicationHandlerStop
        if name!='rep':return
        if day_at(msg.date.timestamp())!=day_at():
            raise PublicError('outdated reputation request')
        target=await self.obj.target(update,args)
        mem=await self.bot.get_chat_member(chat.id,target)
        active=(str(getattr(mem,'status','')) in ('member','administrator','creator') or (str(getattr(mem,'status',''))=='restricted' and bool(getattr(mem,'is_member',False))))
        if target==user.id or not active or getattr(getattr(mem,'user',None),'is_bot',False):
            raise PublicError('give reputation to another human member in the group')
        accepted,points=await self.obj.db.call('rep101_vote',chat.id,day_at(),user.id,target,update.update_id)
        if not accepted:
            from .store import TZ as _TZ
            from datetime import datetime as _dt, timedelta as _td
            _now=_dt.now(_TZ)
            _w=(_dt.combine(_now.date()+_td(days=1),_dt.min.time(),_TZ)-_now).total_seconds()
            from ..ui import text as T
            await self.obj.say(update,T.cooldown(_w,'You already gave rep today.'))
            raise ApplicationHandlerStop
        outcome=''
        if points>=10:
            try:outcome=await self.reconcile(chat.id,target,points)
            except Exception as exc:
                LOG.warning('REP vote reconcile deferred %s',type(exc).__name__)
                outcome='promotion pending verification'
        needed=next_cycle(points)-points
        from ..ui import text as T
        from .store import TZ as _TZ
        from datetime import datetime as _dt, timedelta as _td
        _now=_dt.now(_TZ)
        wait=(_dt.combine(_now.date()+_td(days=1),_dt.min.time(),_TZ)-_now).total_seconds()
        who=getattr(getattr(mem,'user',None),'first_name',None) or 'them'
        goal=('the rep tag' if points<10 else 'the next rep cycle')
        extra=None
        if points==10:
            rights=await self.obj.db.call('rep101_rights',chat.id,target)
            if rights and rights['source']=='manual':
                extra='They were already an admin, so their title stays.'
            else:
                extra=('They are now an admin with the rep tag.' if outcome in ('cycle current','permissions updated')
                       else 'Their admin tag is waiting for verification.')
        elif points>10 and outcome=='permissions updated':
            extra='New permissions unlocked.'
        elif points>10 and outcome not in ('cycle current','permissions updated',''):
            extra='Permissions: '+outcome+'.'
        text=T.blocks(T.Raw(f'You gave rep to {T.b(who)}. They now have {T.num(points)} rep.'),
                      T.lines(f'{T.count(needed,"more point")} to reach {goal}.', extra),
                      f'Next rep in {T.span(wait)}.')
        await self.obj.say(update,text)
        raise ApplicationHandlerStop


def install(obj):
    if getattr(obj,'_rep101',None):return obj._rep101
    _sql_attach()
    sys=System(obj)
    orig_start=obj.rep.start
    orig_tick=obj.rep.tick
    async def start():
        await obj.db.call('rep101_init')
        await orig_start()
    async def tick():
        return await sys.tick(orig_tick)
    obj.rep.start=start
    obj.rep.tick=tick
    obj.rep.review=sys.review
    # Before previous REP guard; ApplicationHandlerStop prevents double votes.
    h=CommandHandler(('rep','repstatus'),sys.command)  # /reps lives in reps111
    obj.r.app.add_handler(h,group=-1_000_020)
    obj.r.wrap_handler(h)
    bare=MessageHandler(filters.TEXT & ~filters.COMMAND,sys.bare)
    obj.r.app.add_handler(bare,group=-1_000_021)
    obj.r.wrap_handler(bare)
    obj._rep101=sys
    from .reps111 import install as _reps111_install
    _reps111_install(obj)
    return sys
