"""Mount Mini Bet under /arena on Chess aiohttp server and existing HTTPS tunnel.

No second web server or Cloudflare process. Never expose DB or bot credentials to clients.
"""
from __future__ import annotations
import asyncio
import json
import logging
import re
import time
from pathlib import Path
from aiohttp import web
from .engine import ArenaError
from .server import validate_init_data

LOG=logging.getLogger('media_guard.mini_bet.bridge')
FILES=Path(__file__).resolve().parent/'web'
CSP=("default-src 'none'; script-src 'self' https://telegram.org; "
     "style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
     "form-action 'none'; frame-ancestors https://web.telegram.org https://*.telegram.org")
HEADERS={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
         'Referrer-Policy':'no-referrer','Content-Security-Policy':CSP}
# MG_BET_GAMEPLAY_62819: prevent stale JS cache and keep one Chess tunnel.


def mount_chess(chess,app):
    mini=getattr(getattr(chess.feature,'service',None),'arena',None)
    if mini is None or not hasattr(mini,'engine'):
        LOG.warning('Mini Bet not found; Chess routes retained unchanged')
        return
    # One instance for each WebChess object; reset naturally after a full bot restart.
    rates={}
    async def redirect(req):
        raise web.HTTPFound('/arena/')
    app.router.add_get('/arena',redirect)
    async def assets(req):
        name=req.path.rsplit('/',1)[-1] or 'index.html'
        if name not in ('index.html','app.css','app.js','game_logic.js'):
            raise web.HTTPNotFound()
        mime={'index.html':'text/html','app.css':'text/css','app.js':'application/javascript','game_logic.js':'application/javascript'}[name]
        return web.Response(body=(FILES/name).read_bytes(),content_type=mime,
                            charset='utf-8',headers=HEADERS)
    async def health(req):
        return web.json_response({'ok':True,'service':'arena'},headers=HEADERS)
    async def api(req):
        public=chess.url
        if not isinstance(public,str) or not public.startswith('https://'):
            return web.json_response({'ok':False,'error':'HTTPS Indisponível.'},status=503,headers=HEADERS)
        from urllib.parse import urlsplit
        parsed=urlsplit(public)
        origin=f'{parsed.scheme}://{parsed.netloc}'
        if req.headers.get('Origin')!=origin:
            return web.json_response({'ok':False,'error':'Origem Inválida.'},status=403,headers=HEADERS)
        if req.content_type!='application/json':
            return web.json_response({'ok':False,'error':'Formato Inválido.'},status=415,headers=HEADERS)
        if req.content_length is None or not 1<=req.content_length<=4096:
            return web.json_response({'ok':False,'error':'Tamanho Inválido.'},status=413,headers=HEADERS)
        try:
            uid=validate_init_data(req.headers.get('X-Telegram-Init-Data',''),chess.feature.bot.token)
            now=time.monotonic()
            if len(rates)>6000:
                rates.clear()
            begin,count=rates.get(uid,(now,0))
            if now-begin>=15:begin,count=now,0
            rates[uid]=(begin,count+1)
            if count>=35:
                return web.json_response({'ok':False,'error':'Muitas Solicitações.'},status=429,headers=HEADERS)
            body=json.loads(await req.read())
            if not isinstance(body,dict) or len(body)>5:
                raise ArenaError('Solicitação Inválida.')
            mid=body.get('match')
            if not isinstance(mid,str) or not re.fullmatch('[0-9a-f]{24}',mid):
                raise ArenaError('Partida Inválida.')
            action=body.get('action')
            engine=mini.engine
            if action=='state':
                result=await asyncio.to_thread(engine.state,mid,uid)
            elif action in ('choose','accept','decline','cancel'):
                if action=='choose':
                    await asyncio.to_thread(engine.choose,mid,uid,body.get('game'),body.get('stake'))
                elif action=='accept':
                    await asyncio.to_thread(engine.accept,mid,uid)
                else:
                    await asyncio.to_thread(engine.close_invite,mid,uid,'declined' if action=='decline' else 'cancelled')
                # Mutation methods return limited fields. Refresh full view including balance.
                result=await asyncio.to_thread(engine.state,mid,uid)
            else:raise ArenaError('Ação Inválida.')
            return web.json_response({'ok':True,'data':result},headers=HEADERS)
        except (ArenaError,ValueError,TypeError,json.JSONDecodeError) as exc:
            return web.json_response({'ok':False,'error':str(exc)[:200]},status=400,headers=HEADERS)
        except asyncio.CancelledError:raise
        except Exception:
            LOG.exception('Mini Bet HTTP request failed')
            return web.json_response({'ok':False,'error':'Falha Interna.'},status=503,headers=HEADERS)
    app.router.add_get('/arena/',assets)
    app.router.add_get('/arena/index.html',assets)
    app.router.add_get('/arena/app.css',assets)
    app.router.add_get('/arena/app.js',assets)
    app.router.add_get('/arena/game_logic.js',assets)
    app.router.add_get('/arena/healthz',health)
    app.router.add_post('/arena/api/v1/action',api)
    LOG.info('Mini Bet mounted on Chess HTTPS origin: /arena/ (single tunnel)')
