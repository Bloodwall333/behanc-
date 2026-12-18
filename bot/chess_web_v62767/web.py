"""Self-hosted Telegram-authenticated chess app + optional temporary HTTPS tunnel."""
from __future__ import annotations
import asyncio
import html
import json
import logging
import os
import re
import shutil
import time
import secrets
from pathlib import Path
from urllib.parse import urlparse
from aiohttp import web, ClientSession, ClientTimeout
from .security import verify_init_data, InvalidInitData

LOG=logging.getLogger('media_guard.chess_web62767')
BASE=Path(__file__).resolve().parent
TEMP_HOST=re.compile(r'https://[a-z0-9-]+\.trycloudflare\.com')

class WebChess:
    def __init__(self,feature):
        self.feature=feature;self.runner=None;self.site=None;self.proc=None
        self._lock=asyncio.Lock();self.url=None;self.reader_task=None
        self.port=int(os.environ.get('BEHANC_CHESS_PORT','18467'))
        self._rates={}
        self._watches={}  # MG20_CHESS_MUSIC_62820
        self._watch_active={}
        self._last_verified=0.0
        # Identity is not an auth key. It only ensures the public URL targets this process.
        self._instance=secrets.token_urlsafe(18)
        # Human-readable tunnel status for /chess: idle | starting | ready | failed.
        self.state='idle';self.last_error='';self.registered=False

    def _public_config(self):
        configured=os.environ.get('BEHANC_CHESS_PUBLIC_URL','').strip().rstrip('/')
        if not configured:return None
        parsed=urlparse(configured)
        if (parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.port not in (None,443)
            or parsed.path not in ('','/')):
            raise RuntimeError('chess public URL must be an HTTPS origin with no path or credentials')
        return configured

    async def _probe(self,url):
        """Public URL is usable only when HTTPS returns this exact local instance."""
        try:
            timeout=ClientTimeout(total=8,connect=5)
            async with ClientSession(timeout=timeout,trust_env=False) as session:
                async with session.get(url+'/health',allow_redirects=False,headers={'Cache-Control':'no-cache'}) as res:
                    if res.status!=200:return False
                    data=await res.json(content_type='application/json')
                    return data.get('ok') is True and data.get('instance')==self._instance
        except (asyncio.CancelledError,KeyboardInterrupt):raise
        except Exception:return False

    async def _ready(self,url,budget):
        deadline=time.monotonic()+budget
        while True:
            if await self._probe(url):
                self._last_verified=time.monotonic()
                return True
            if self.proc is not None and self.proc.returncode is not None:return False
            if time.monotonic()>=deadline:return False
            await asyncio.sleep(1.5)

    def status_text(self):
        """Short English status for chat replies."""
        if self.state=='ready' and self.url:return 'Chess server: online.'
        if self.state=='failed':
            return 'Chess server: offline. '+(self.last_error or 'The HTTPS tunnel could not start.')+' It retries automatically.'
        return 'Chess server: starting. The free HTTPS tunnel needs up to a minute after boot.'

    async def ensure(self):
        async with self._lock:
            if self.state!='ready':self.state='starting'
            try:
                url=await self._ensure_locked()
            except asyncio.CancelledError:raise
            except BaseException as exc:
                self.state='failed'
                self.last_error=str(exc)[:160] if isinstance(exc,RuntimeError) else 'Unexpected tunnel error.'
                raise
            self.state='ready';self.last_error=''
            return url

    async def _ensure_locked(self):
        if True:
            await self._serve()
            configured=self._public_config()
            if configured:
                # For a named tunnel, the external URL is configured by the operator.
                # No random quick tunnel is launched alongside it.
                token=os.environ.get('BEHANC_CHESS_TUNNEL_TOKEN','').strip()
                budget=7
                if token:
                    # Named tunnel run from this device; the public URL (e.g. a Workers VPC
                    # proxy on workers.dev) reaches it. Restart it whenever it has exited.
                    if self.proc is None or self.proc.returncode is not None:
                        binary=self._cloudflared()
                        if not binary:raise RuntimeError('cloudflared is unavailable')
                        from ..portable_env import ROOT
                        (ROOT/'logs').mkdir(exist_ok=True)
                        log=open(ROOT/'logs'/'cloudflared.log','ab')
                        proto=os.environ.get('BEHANC_CHESS_TUNNEL_PROTOCOL','http2').strip() or 'http2'
                        self.proc=await asyncio.create_subprocess_exec(
                            binary,'tunnel','--no-autoupdate','--edge-ip-version',
                            os.environ.get('BEHANC_CHESS_TUNNEL_IP','4').strip() or '4',
                            '--protocol',proto,'run','--token',token,
                            env=tunnel_env(),stdout=log,stderr=log,stdin=asyncio.subprocess.DEVNULL)
                        log.close()
                        budget=45
                elif self.proc is not None:await self._stop_tunnel()
                if self.url==configured and time.monotonic()-self._last_verified<12:
                    return configured
                if not await self._ready(configured,budget):
                    self.url=None
                    raise RuntimeError('configured chess HTTPS origin is unreachable or points to another service')
                self.url=configured
                return configured
            if self.url and self.proc and self.proc.returncode is None:
                # MG_BET_DNS_628172: never reuse an unverified public hostname.
                if await self._ready(self.url,20):return self.url
            # On a dead endpoint, discard the old hostname before starting a new tunnel.
            await self._stop_tunnel()
            binary=self._cloudflared() or await self._download_cloudflared()
            if not binary:
                raise RuntimeError('cloudflared is missing and could not be downloaded.')
            self._kill_stale()
            self.registered=False
            # http2: QUIC (UDP 7844) is blocked on many mobile networks.
            proto=os.environ.get('BEHANC_CHESS_TUNNEL_PROTOCOL','http2').strip() or 'http2'
            try:os.chmod(binary,0o755)
            except OSError:pass
            self.proc=await asyncio.create_subprocess_exec(
                *tunnel_cmd(binary,proto,self.port),env=tunnel_env(),
                stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL,limit=131072)
            try:
                candidate=await asyncio.wait_for(self._wait_url(),timeout=60)
                self.reader_task=asyncio.create_task(self._drain_log())
                # trycloudflare DNS can take 10-60 s to propagate; be patient.
                if not await self._ready(candidate,90):
                    # Python's resolver (proot) may lag behind Telegram's; a registered
                    # edge connection is good evidence the tunnel is serving.
                    if self.registered and self.proc is not None and self.proc.returncode is None:
                        LOG.warning('Chess tunnel registered but local probe could not resolve it; using it anyway')
                    else:
                        raise RuntimeError('The temporary HTTPS URL never became reachable (network or DNS).')
                self.url=candidate
                return candidate
            except BaseException:
                await self._stop_tunnel()
                raise

    def _cloudflared(self):
        return find_cloudflared()

    async def _wait_url(self):
        tail=[]
        while self.proc is not None and self.proc.returncode is None:
            raw=await self.proc.stderr.readline()
            if not raw:break
            line=raw.decode('utf-8','replace')
            tail=(tail+[line.strip()])[-8:]
            if 'Registered tunnel connection' in line:self.registered=True
            match=TEMP_HOST.search(line)
            if match:return match.group(0)
        code=None
        if self.proc is not None:
            try:code=await asyncio.wait_for(self.proc.wait(),3)
            except Exception:pass
        LOG.warning('cloudflared exited (code=%s) | last output:\n  %s',code,'\n  '.join(tail) or '(nothing)')
        hint=tail[-1][-160:] if tail else 'no output'
        raise RuntimeError(f'cloudflared exited before announcing an HTTPS address (code={code}): {hint}')

    async def _download_cloudflared(self):
        """Last-resort fetch when install.sh could not download the binary."""
        import platform
        from ..portable_env import ROOT, native_binary_usable
        arch={'aarch64':'arm64','arm64':'arm64','armv7l':'arm','armv8l':'arm','x86_64':'amd64','amd64':'amd64'}.get(platform.machine().lower())
        if not arch:return None
        dest=Path(os.environ.get('MG_ROOT',str(ROOT)))/'.tools/cloudflared'
        try:
            dest.parent.mkdir(parents=True,exist_ok=True)
            part=dest.with_suffix('.part')
            async with ClientSession(timeout=ClientTimeout(total=180)) as session:
                async with session.get('https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-'+arch) as res:
                    if res.status!=200:return None
                    with part.open('wb') as f:
                        async for chunk in res.content.iter_chunked(1<<16):f.write(chunk)
            part.chmod(0o755);part.replace(dest)
            return str(dest) if native_binary_usable(dest) else None
        except Exception as exc:
            LOG.warning('cloudflared download failed: %s',type(exc).__name__)
            return None

    def _kill_stale(self):
        """Terminate cloudflared left over from a previous bot process (same port)."""
        needle=f'127.0.0.1:{self.port}'.encode()
        me=os.getpid()
        try:entries=os.listdir('/proc')
        except OSError:return
        for name in entries:
            if not name.isdigit() or int(name)==me:continue
            try:
                cmd=Path('/proc',name,'cmdline').read_bytes()
                if b'cloudflared' in cmd.split(b'\0',1)[0] and b'tunnel' in cmd and needle in cmd:
                    os.kill(int(name),15);LOG.info('Stopped stale cloudflared pid=%s',name)
            except (OSError,ValueError):continue

    async def _drain_log(self):
        try:
            while self.proc and self.proc.returncode is None:
                raw=await self.proc.stderr.readline()
                if not raw:break
                if b'Registered tunnel connection' in raw:self.registered=True
        except asyncio.CancelledError:raise
        except Exception:LOG.debug('tunnel log stream closed')

    async def _stop_tunnel(self):
        if self.reader_task:
            self.reader_task.cancel()
            await asyncio.gather(self.reader_task,return_exceptions=True)
            self.reader_task=None
        proc=self.proc
        self.proc=None;self.url=None;self._last_verified=0;self.registered=False
        if proc and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(),timeout=4)
            except asyncio.TimeoutError:
                proc.kill();await proc.wait()
            except ProcessLookupError:pass

    async def _serve(self):
        if self.runner:return
        app=web.Application(client_max_size=8192)
        app.router.add_get('/',self.index)
        app.router.add_get('/banner.png',self.banner)
        app.router.add_get('/fonts/{name}',self.font)
        app.router.add_get('/sfx/{name}',self.sound)
        app.router.add_get('/app.js',self.script)
        app.router.add_get('/health',self.health)
        app.router.add_get('/pieces/{name}',self.piece)
        app.router.add_get('/avatar/{room}/{side}',self.avatar)
        app.router.add_post('/api/{method}',self.api)
        # MG_MINI_CHESS_BRIDGE_62817 | Shares Chess origin, TLS and tunnel.
        from ..mini_bet.chess_bridge import mount_chess
        mount_chess(self,app)
        self.runner=web.AppRunner(app,access_log=None)
        try:
            await self.runner.setup()
            self.site=web.TCPSite(self.runner,'127.0.0.1',self.port)
            await self.site.start()
        except BaseException:
            await self.runner.cleanup();self.runner=None;raise

    async def close(self):
        await self._stop_tunnel()
        if self.runner:await self.runner.cleanup()
        self.url=None;self.runner=None;self.site=None

    async def health(self,request):
        return web.json_response({'ok':True,'instance':self._instance},headers={'Cache-Control':'no-store'})

    async def index(self,request):
        data=(BASE/'static/index.html').read_bytes()
        return web.Response(body=data,content_type='text/html',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer','Content-Security-Policy':"default-src 'self'; script-src 'self' https://telegram.org; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; frame-ancestors https://web.telegram.org https://*.telegram.org"})
    async def script(self,request):
        return web.FileResponse(BASE/'static/app.js',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
    async def banner(self,request):
        return web.FileResponse(BASE/'static/banner.png',headers={'Cache-Control':'public, max-age=3600','X-Content-Type-Options':'nosniff'})
    async def font(self,request):
        name=request.match_info.get('name','')
        if name not in ('Inter-Regular.otf','Inter-Medium.otf','Inter-SemiBold.otf','Inter-Bold.otf'):
            raise web.HTTPNotFound()
        return web.FileResponse(BASE.parent.parent/'assets/fonts'/name,
            headers={'Cache-Control':'public, max-age=604800, immutable','Content-Type':'font/otf',
                     'X-Content-Type-Options':'nosniff'})
    async def sound(self,request):
        name=request.match_info.get('name','')
        if name not in ('move_v62820.wav','capture_v62820.wav'):
            raise web.HTTPNotFound()
        return web.FileResponse(BASE/'static/sfx'/name,
            headers={'Cache-Control':'public, max-age=604800, immutable',
                     'X-Content-Type-Options':'nosniff'})

    async def piece(self,request):
        name=request.match_info.get('name','')
        if not re.fullmatch('[wb][KQRBNP]\\.svg',name):raise web.HTTPNotFound()
        return web.FileResponse(BASE/'static/pieces'/name,headers={'Cache-Control':'public, max-age=604800, immutable',
            'Content-Type':'image/svg+xml','X-Content-Type-Options':'nosniff'})

    async def avatar(self,request):
        """Player photo for the board bars. initData travels in a header and is verified."""
        room=request.match_info.get('room','');side=request.match_info.get('side','')
        if not re.fullmatch('[0-9a-f]{16}',room) or side not in ('white','black'):raise web.HTTPNotFound()
        try:
            user=verify_init_data(request.headers.get('X-Init-Data',''),self.feature.bot.token)
        except InvalidInitData:
            return web.Response(status=401)
        if not self._rate(user['id']):return web.Response(status=429)
        s=await self.feature.store.get(room)
        if not s or user['id'] not in (s.get('owner_id'),s.get('black_id'),s.get('target_id')) and not (
                s.get('mode')=='pvp' and s.get('black_id') is None):
            return web.Response(status=404)
        target=s.get(side+'_id')
        if not isinstance(target,int) or target<=0:return web.Response(status=404)
        try:
            from ..native_avatar_v62881 import user_photo_from_service
            raw=await asyncio.wait_for(user_photo_from_service(self.feature.service,target),timeout=12)
        except Exception:
            raw=None
        if not raw:return web.Response(status=404,headers={'Cache-Control':'private, max-age=300'})
        kind='image/png' if raw[:4]==b'\x89PNG' else 'image/webp' if raw[8:12]==b'WEBP' else 'image/jpeg'
        return web.Response(body=raw,content_type=kind,headers={'Cache-Control':'private, max-age=1800','X-Content-Type-Options':'nosniff'})

    def _rate(self,uid):
        now=time.monotonic();bucket=self._rates.get(uid)
        if len(self._rates)>10000:
            self._rates={k:v for k,v in self._rates.items() if v[0]>=now-15}
        if bucket is None or bucket[0]<now-15:bucket=[now,0];self._rates[uid]=bucket
        bucket[1]+=1
        # mild throttling: polling every 2s, max 35/15s
        return bucket[1]<=35
    # MG20_CHESS_MUSIC_62820: one long-poll per client, room-version notification.
    async def watch(self,room,uid,body,user):
        key=(room,uid)
        count=self._watch_active.get(key,0)
        if count>=2:
            return web.json_response({'error':'Concurrent watch limit'},status=429)
        self._watch_active[key]=count+1
        try:
            first=await self.feature.action('state',room,uid,body,user=user)
            requested=body.get('version')
            if requested!=first.get('version') or first.get('result'):
                return web.json_response(first,headers={'Cache-Control':'no-store'})
            event=self._watches.get(room)
            if event is None:
                event=asyncio.Event()
                self._watches[room]=event
            current=await self.feature.action('state',room,uid,body,user=user)
            if current.get('version')!=requested or current.get('result'):
                return web.json_response(current,headers={'Cache-Control':'no-store'})
            try:
                await asyncio.wait_for(event.wait(),timeout=9)
            except asyncio.TimeoutError:
                pass
            latest=await self.feature.action('state',room,uid,body,user=user)
            return web.json_response(latest,headers={'Cache-Control':'no-store'})
        finally:
            new=self._watch_active.get(key,1)-1
            if new:self._watch_active[key]=new
            else:self._watch_active.pop(key,None)

    def notify(self,room):
        event=self._watches.pop(room,None)
        if event is not None:event.set()
        if len(self._watches)>1000:
            old=next(iter(self._watches))
            self._watches.pop(old).set()
    async def api(self,request):
        method=request.match_info['method']
        if method not in ('state','create','accept','move','undo','resign','undo_answer','draw','draw_answer','watch'):
            return web.json_response({'error':'Unknown action'},status=404)
        if request.content_type!='application/json':return web.json_response({'error':'JSON required'},status=415)
        try:
            body=await request.json()
            if not isinstance(body,dict):raise ValueError('Invalid body')
            auth=body.get('initData','')
            user=verify_init_data(auth,self.feature.bot.token)
            uid=user['id']
            if not self._rate(uid):return web.json_response({'error':'Too many requests'},status=429)
            room=body.get('room')
            if not isinstance(room,str) or not re.fullmatch('[0-9a-f]{16}',room):raise ValueError('Invalid room')
            if method=='watch':
                return await self.watch(room,uid,body,user)
            result=await self.feature.action(method,room,uid,body,user=user)  # BEHANC_CHESS_62769
            if method in ('create','accept','move','undo','resign','undo_answer','draw','draw_answer'):
                self.notify(room)
            return web.json_response(result,headers={'Cache-Control':'no-store'})
        except InvalidInitData as exc:return web.json_response({'error':str(exc)},status=401)
        except PermissionError as exc:return web.json_response({'error':str(exc)},status=403)
        except (ValueError,KeyError) as exc:return web.json_response({'error':str(exc)},status=400)
        except Exception:
            LOG.exception('chess mini app request failed')
            return web.json_response({'error':'Temporary server error'},status=503)


CA_PATHS=('/etc/ssl/certs/ca-certificates.crt','/etc/pki/tls/certs/ca-bundle.crt',
          '/data/data/com.termux/files/usr/etc/tls/cert.pem','/etc/ssl/cert.pem')


def ensure_resolv_conf(path='/etc/resolv.conf'):
    """proot Ubuntu often ships no usable resolv.conf; cloudflared (Go) then cannot resolve the edge."""
    try:
        text=open(path).read() if os.path.exists(path) else ''
        if 'nameserver' in text:return False
        with open(path,'w') as fh:fh.write('nameserver 1.1.1.1\nnameserver 8.8.8.8\n')
        LOG.warning('Wrote %s (it had no nameserver) so cloudflared can resolve',path)
        return True
    except OSError:
        return False


def tunnel_env():
    """proot/Android: point cloudflared (Go) at a real CA bundle; Go finds none on its own there."""
    ensure_resolv_conf()
    env=dict(os.environ)
    if not env.get('SSL_CERT_FILE'):
        for path in CA_PATHS:
            if os.path.isfile(path):env['SSL_CERT_FILE']=path;break
    return env


def tunnel_cmd(binary,proto,port):
    ipv=os.environ.get('BEHANC_CHESS_TUNNEL_IP','4').strip() or '4'
    return [binary,'tunnel','--no-autoupdate','--edge-ip-version',ipv,'--protocol',proto,
            '--url',f'http://127.0.0.1:{port}']


def find_cloudflared():
    from ..portable_env import ROOT, native_binary_usable
    forced=os.environ.get('BEHANC_CLOUDFLARED','').strip()
    if forced and native_binary_usable(forced):return forced
    local_tool=Path(os.environ.get('MG_ROOT',str(ROOT)))/'.tools/cloudflared'
    if local_tool.exists():
        try:local_tool.chmod(0o755)
        except OSError:pass
    if native_binary_usable(local_tool):return str(local_tool)
    result=shutil.which('cloudflared')
    if result and native_binary_usable(result):return result
    for path in ('/usr/local/bin/cloudflared','/data/data/com.termux/files/usr/bin/cloudflared'):
        if native_binary_usable(Path(path)):return path
    return None
