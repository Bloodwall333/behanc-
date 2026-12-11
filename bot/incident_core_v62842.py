"""Stdlib-only, structured incident spool. Never serialize exception messages,
Telegram updates, locals, environment values, tokens or network URLs.
"""
from __future__ import annotations
from collections import OrderedDict
import ast
from datetime import datetime,timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
import urllib.request
import urllib.error

# Loaded by the bot after Config.load(). The standalone bootstrap sets this
# from the same validated .env. No group identity is copied across migrations.
GROUP=int(os.environ.get('VOICE_CHAT_ID','0'))
CAUSES={
 'sqlite_busy':'SQLite writer contention; the affected transaction must complete or roll back.',
 'storage_closed':'An update accessed storage after closure; inspect client shutdown ordering.',
 'syntax':'Python syntax validation failed before startup.',
 'native':'The native process failed; inspect the native worker and platform compatibility.',
 'network':'An external request failed or timed out; delivery may be uncertain.',
 'rate_limit':'The external service requested a cooldown.',
 'source':'An external content source was unavailable.',
 'account':'Telegram restricted the account or rejected a peer; verify account and group access.',
 'counter':'Accounting integrity differed from the recorded evidence; preserve the database for review.',
 'stall':'The event loop stopped responding within the expected heartbeat window.',
 'code':'An application error was observed; the root cause requires the reported code location.',
 'install':'The offline patch installation check failed; code changes were stopped or rolled back.'}

def safe_name(value):
    return re.sub(r'[^A-Za-z0-9_.<>/-]','_',str(value))[:120]

def classify(error):
    # Message is inspected locally for classification only and then discarded.
    s=str(error).lower();name=type(error).__name__
    if 'database is locked' in s or 'database table is locked' in s:return 'sqlite_busy'
    if 'closed database' in s:return 'storage_closed'
    if isinstance(error,SyntaxError):return 'syntax'
    if name=='RetryAfter':return 'rate_limit'
    if name in ('TimedOut','NetworkError','TimeoutError','ConnectionError'):return 'network'
    if name=='SourceUnavailable':return 'source'
    if 'frozen_method' in s or 'peer_id_invalid' in s:return 'account'
    return 'code'

def incident(component,error=None,*,cause=None,error_class=None,frames=None,exit_code=None):
    trace=[]
    if error is not None:
        tb=error.__traceback__
        while tb:
            code=tb.tb_frame.f_code
            trace.append({'file':safe_name(Path(code.co_filename).name),
                          'line':int(tb.tb_lineno),'function':safe_name(code.co_name)})
            tb=tb.tb_next
        if isinstance(error,SyntaxError):
            trace.append({'file':safe_name(Path(error.filename or 'module.py').name),
                          'line':int(error.lineno or 0),'function':'module'})
    item={'component':safe_name(component),'error_class':safe_name(error_class or (type(error).__name__ if error is not None else 'ObservedError')),
          'cause':cause or (classify(error) if error is not None else 'code'),'frames':trace[-8:] if frames is None else frames[:8]}
    # BE424_RUNTIME_XP: retain safe binding diagnostics without raw messages.
    if isinstance(error,TypeError):
        message=str(error)
        checks=(('unexpected_keyword',r"unexpected keyword argument '([A-Za-z_][A-Za-z0-9_]*)'"),
                ('missing_argument',r"required (?:keyword-only|positional) argument: '([A-Za-z_][A-Za-z0-9_]*)'"),
                ('multiple_values',r"multiple values for argument '([A-Za-z_][A-Za-z0-9_]*)'"))
        for category,pattern in checks:
            match=re.search(pattern,message)
            if match:
                item['binding_error']=category
                if match[1] in {'self','chat_id','kind','scheduled','difficulty'}:item['argument']=match[1]
                break
        else:item['binding_error']='other_type_error'
    if item['cause'] not in CAUSES:item['cause']='code'
    if exit_code is not None:item['exit_code']=int(exit_code)
    if error is not None and isinstance(getattr(error,'sqlite_errorcode',None),int):
        item['sqlite_errorcode']=int(error.sqlite_errorcode)
    item['fingerprint']=hashlib.sha256(json.dumps(item,sort_keys=True).encode()).hexdigest()[:16]
    item['first_at']=item['last_at']=int(time.time());item['count']=1
    return item

def atomic(path,data):
    path=Path(path)
    if path.is_symlink() or path.parent.is_symlink():raise OSError('Unsafe incident path')
    fd,name=tempfile.mkstemp(prefix='.be42-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:
            os.fchmod(f.fileno(),0o600);f.write(data);f.flush();os.fsync(f.fileno())
        os.replace(name,path)
        fd=os.open(path.parent,os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)
    finally:
        if os.path.exists(name):os.unlink(name)

class IncidentStore:
    def __init__(self,folder,channel):
        self.folder=Path(folder);self.channel=channel
        for p in (self.folder,*self.folder.parents):
            if p.is_symlink():raise OSError('Symbolic incident path refused')
        self.folder.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(self.folder,0o700)
        self.path=self.folder/'state.json';self.pending=OrderedDict();self.next_send=0;self.overflow=0;self.uncertain=0
        if self.path.exists():
            state=json.loads(self.path.read_text())
            if state.get('version')!=42 or state.get('channel')!=channel:raise ValueError('Unknown incident spool')
            self.pending=OrderedDict((x['fingerprint'],x) for x in state['pending'][:128])
            self.next_send=min(float(state.get('next_send',0)),time.time()+3600)
            self.overflow=int(state.get('overflow',0));self.uncertain=int(state.get('uncertain',0))
            # A process dying during send has an ambiguous delivery outcome.
            if state.get('inflight'):self.uncertain+=1
        self.save()

    def save(self,inflight=None):
        atomic(self.path,(json.dumps({'version':42,'channel':self.channel,'pending':list(self.pending.values()),
            'next_send':self.next_send,'overflow':self.overflow,'uncertain':self.uncertain,'inflight':inflight},ensure_ascii=True)+'\n').encode())

    def add(self,item):
        key=item['fingerprint'];old=self.pending.get(key)
        if old:
            old['count']+=item['count'];old['last_at']=max(old['last_at'],item['last_at'])
        elif len(self.pending)<128:self.pending[key]=dict(item)
        else:self.overflow+=item['count']

    def prepare(self,*,force=False):
        if not self.pending or (not force and time.time()<self.next_send):return None
        now=int(time.time());items=list(self.pending.values());overflow=self.overflow
        self.pending.clear();self.overflow=0;self.next_send=now+300
        fname=datetime.now(timezone.utc).strftime('BEHANC_'+self.channel.upper()+'_%Y%m%d_%H%M%S_')+secrets.token_hex(4)+'.log'
        meta={'channel':self.channel,'observed_errors':sum(x['count'] for x in items)+overflow,
              'distinct_fingerprints':len(items),'overflow_events':overflow,'generated_at_utc':datetime.now(timezone.utc).isoformat(),
              'delivery':'prepared','historical_data_modified':False,
              'note':'Counts describe captured error observations, not independently confirmed root causes.',
              'errors':[{**x,'cause_hint':CAUSES[x['cause']]} for x in items]}
        path=self.folder/fname;atomic(path,('BEHANC INTEGRITY · '+self.channel.upper()+' REPORT\n'+json.dumps(meta,indent=2,ensure_ascii=True)+'\n').encode())
        self.save(inflight=fname)
        # Only owned, regular report files; never delete arbitrary user logs.
        files=sorted((p for p in self.folder.glob('BEHANC_'+self.channel.upper()+'_*.log')
                      if p!=path and p.is_file() and not p.is_symlink()),
                     key=lambda p:(p.stat().st_mtime_ns,p.name))
        # Keep the current outgoing report even when several random filenames
        # share a timestamp; finish() must never recreate a pruned 13th file.
        for old in files[:-11]:old.unlink()
        return path,items,overflow,meta

    def finish(self,batch,outcome):
        path,items,overflow,meta=batch
        meta['delivery']=outcome
        atomic(path,('BEHANC INTEGRITY · '+self.channel.upper()+' REPORT\n'+json.dumps(meta,indent=2,ensure_ascii=True)+'\n').encode())
        if outcome=='definite_failure':
            for item in items:self.add(item)
            self.overflow+=overflow;self.next_send=time.time()+600
        elif outcome=='uncertain':self.uncertain+=1
        self.save()

def owner_from(root,env):
    raw=env.get('OWNER_ID') or env.get('ADMIN_ID') or env.get('ADMIN_USER_ID')
    if raw:
        uid=int(raw)
        if uid<=0:raise ValueError('Invalid administrator ID')
        return uid
    tree=ast.parse((Path(root)/'bot/handlers.py').read_text())
    values=[n.value.value for n in tree.body if isinstance(n,ast.Assign) and isinstance(n.value,ast.Constant)
            and any(isinstance(t,ast.Name) and t.id=='OWNER_ID' for t in n.targets)]
    if len(values)!=1 or type(values[0]) is not int or values[0]<=0:raise ValueError('Administrator ID unavailable')
    return values[0]

def env_file(root):
    # No shell evaluation, imports or expansion of .env contents.
    out={}
    for line in (Path(root)/'.env').read_text().splitlines():
        s=line.strip()
        if s.startswith('export '):s=s[7:]
        if not s or s.startswith('#') or '=' not in s:continue
        key,value=s.split('=',1);key=key.strip();value=value.strip()
        if value.startswith(('"',"'")):
            try:value=ast.literal_eval(value)
            except (ValueError,SyntaxError):raise ValueError('Unsupported quoted configuration') from None
        else:value=value.split(' #',1)[0].rstrip()
        out[key]=str(value)
    return out

def caption(owner,user,meta):
    username=getattr(user,'username',None) if not isinstance(user,dict) else user.get('username')
    label='@'+username if username and re.fullmatch(r'[A-Za-z0-9_]{5,32}',username) else 'Administrator'
    mention=f'<a href="tg://user?id={int(owner)}">{html.escape(label)}</a>'
    hints=list(dict.fromkeys(x['cause'] for x in meta['errors']))[:3]
    return (f'{mention}\nBEHANC · {meta["channel"].capitalize()} incident report\n'
            f'Errors observed: {meta["observed_errors"]} · Types: {meta["distinct_fingerprints"]}\n'
            f'Cause categories: {", ".join(hints)}\nDetails and code locations: attached .log')

def api(token,method,data,*,multipart=None):
    url='https://api.telegram.org/bot'+token+'/'+method
    if multipart is None:
        body=json.dumps(data).encode();headers={'Content-Type':'application/json'}
    else:
        path=multipart;boundary='be42'+secrets.token_hex(16);parts=[]
        for key,value in data.items():
            parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n').encode())
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{path.name}"\r\nContent-Type: text/plain\r\n\r\n').encode()+path.read_bytes()+b'\r\n')
        parts.append(f'--{boundary}--\r\n'.encode());body=b''.join(parts);headers={'Content-Type':'multipart/form-data; boundary='+boundary}
    req=urllib.request.Request(url,data=body,headers=headers,method='POST')
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):return None
    try:
        opener=urllib.request.build_opener(NoRedirect)
        with opener.open(req,timeout=15) as response:result=json.loads(response.read(1_000_000))
    except urllib.error.HTTPError as exc:
        # Do not return URL-bearing HTTPError strings to any logger.
        return {'ok':False,'error_code':int(exc.code)}
    return result
