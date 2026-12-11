"""Loopback-only HTTP backend. Publish ONLY through an HTTPS reverse proxy."""
from __future__ import annotations
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlparse
from .engine import ArenaError, Engine

LOG = logging.getLogger('media_guard.mini_bet')
STATIC=Path(__file__).resolve().parent/'web'


def validate_init_data(raw,token, now=None):
    """Telegram official WebAppData HMAC SHA-256 protocol."""
    if not isinstance(raw,str) or len(raw)>8192 or not raw:raise ArenaError('Sessão Telegram Inválida.')
    pairs=parse_qsl(raw,keep_blank_values=True,max_num_fields=36)
    data={}
    for k,v in pairs:
        if k in data or not re.fullmatch(r'[A-Za-z_]{1,64}',k):raise ArenaError('Sessão Telegram Inválida.')
        data[k]=v
    original=data.pop('hash',None)
    if not original or not re.fullmatch('[0-9a-fA-F]{64}',original):raise ArenaError('Assinatura Inválida.')
    # Token-based HMAC includes signature when supplied; only hash is excluded.
    text='\n'.join(k+'='+v for k,v in sorted(data.items()))
    secret=hmac.new(b'WebAppData',token.encode(),hashlib.sha256).digest()
    digest=hmac.new(secret,text.encode(),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(digest,original.lower()):raise ArenaError('Assinatura Inválida.')
    timestamp=data.get('auth_date','')
    if not timestamp.isdigit():raise ArenaError('Sessão Sem Data.')
    now=time.time() if now is None else now
    if not 0<=now-int(timestamp)<=3600:raise ArenaError('Sessão Expirada. Reabra A Partida.')
    try: user=json.loads(data['user'])
    except (KeyError,ValueError,TypeError):raise ArenaError('Usuário Inválido.') from None
    uid=user.get('id')
    if type(uid) is not int or uid<=0 or user.get('is_bot'):
        raise ArenaError('Usuário Inválido.')
    return uid


def make_handler(engine,token,external_url):
    origin=f'{urlparse(external_url).scheme}://{urlparse(external_url).netloc}'
    class Handler(BaseHTTPRequestHandler):
        server_version='BEHANC-Mini/1'
        sys_version=''
        protocol_version='HTTP/1.1'
        def log_message(self,*args):
            return # never log Telegram initData, ids or credentials
        def _reply(self,status,body,ctype='application/json; charset=utf-8'):
            out=body if isinstance(body,bytes) else body.encode()
            self.close_connection=True
            self.send_response(status)
            self.send_header('Content-Type',ctype)
            self.send_header('Content-Length',str(len(out)))
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Referrer-Policy','no-referrer')
            self.send_header('X-Frame-Options','DENY')
            self.send_header('Access-Control-Allow-Origin',origin)
            self.send_header('Vary','Origin')
            self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'self' https://telegram.org; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'")
            self.end_headers();self.wfile.write(out)
        def do_GET(self):
            path=self.path.split('?',1)[0]
            if path in ('/','/app','/app/'):
                path='/index.html'
            files={'/index.html':('index.html','text/html; charset=utf-8'),
                   '/app.css':('app.css','text/css; charset=utf-8'),
                   '/app.js':('app.js','text/javascript; charset=utf-8')}
            if path=='/healthz':
                return self._reply(200,b'{"status":"ok"}')
            if path not in files:return self._reply(404,b'{"error":"Not Found"}')
            name,mime=files[path]
            return self._reply(200,(STATIC/name).read_bytes(),mime)
        def do_OPTIONS(self):
            return self._reply(405,b'{"error":"Method Not Allowed"}')
        def do_POST(self):
            if self.path!='/api/v1/action':return self._reply(404,b'{"error":"Not Found"}')
            if self.headers.get('Origin','')!=origin:
                return self._reply(403,b'{"error":"Invalid Origin"}')
            size=self.headers.get('Content-Length','')
            if not size.isdigit() or not 1<=int(size)<=4096:return self._reply(413,b'{"error":"Invalid Body"}')
            if self.headers.get('Content-Type','').split(';')[0].strip().lower()!='application/json':
                return self._reply(415,b'{"error":"Invalid Content Type"}')
            try:
                uid=validate_init_data(self.headers.get('X-Telegram-Init-Data',''),token)
                data=json.loads(self.rfile.read(int(size)))
                if not isinstance(data,dict) or len(data)>5:raise ArenaError('Solicitação Inválida.')
                mid=data.get('match','')
                if not isinstance(mid,str) or not re.fullmatch(r'[a-f0-9]{24}',mid):raise ArenaError('Partida Inválida.')
                action=data.get('action')
                if action=='state':result=engine.state(mid,uid)
                elif action=='choose':result=engine.choose(mid,uid,data.get('game'),data.get('stake'))
                elif action=='accept':result=engine.accept(mid,uid)
                elif action=='decline':result=engine.close_invite(mid,uid,'declined')
                elif action=='cancel':result=engine.close_invite(mid,uid,'cancelled')
                else:raise ArenaError('Ação Inválida.')
                self._reply(200,json.dumps({'ok':True,'data':result},ensure_ascii=False,separators=(',',':')))
            except (ArenaError,ValueError) as exc:
                self._reply(400,json.dumps({'ok':False,'error':str(exc)},ensure_ascii=False))
            except Exception:
                LOG.exception('Unexpected Mini Bet API error')
                self._reply(500,b'{"ok":false,"error":"Falha Interna."}')
    return Handler


class MiniServer:
    def __init__(self,engine,token,base_url,port=8787):
        parsed=urlparse(base_url)
        if parsed.scheme!='https' or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError('BEHANC_MINI_URL must be an absolute public HTTPS URL')
        if not 1024<=int(port)<=65535:raise ValueError('Invalid mini app port')
        self.server=ThreadingHTTPServer(('127.0.0.1',int(port)),make_handler(engine,token,base_url))
        self.server.daemon_threads=True
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True,name='behanc-mini-http')
    def start(self):self.thread.start()
    def stop(self):
        self.server.shutdown();self.server.server_close();self.thread.join(timeout=4)
