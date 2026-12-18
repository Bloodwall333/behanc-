"""Non-invasive command hooks for MediaGuard. Called BEFORE xp.install(app)."""
from __future__ import annotations
import asyncio, html, logging, re, io, os
from functools import partial
from pathlib import Path
from telegram.ext import CommandHandler
import hashlib


def _score(a,b):
    """Stable 0..100 compatibility for a pair of user ids (order independent)."""
    a,b=sorted((int(a),int(b)))
    salt=f'mediaguard-ship-v1:{a}:{b}'.encode()
    return int.from_bytes(hashlib.sha256(salt).digest()[:4],'big')%101


def render_ship(left,right,avatar_left=None,avatar_right=None,percent=None,cover=None):
    """/ship image (bot.ui.renders.ship); ``cover`` from /shipcover shows dimmed behind it."""
    from ..ui.renders import ship
    return ship(left,right,avatar_left,avatar_right,percent,backdrop=cover)

LOG=logging.getLogger('media_guard.ultraviolet')
_NAME=re.compile(r'^@[a-zA-Z0-9_]{5,32}$')


def configure(service,app):
    """Preserve existing handlers and their commands; swap only named output implementations."""
    from ..ship_command_v6140 import ShipCommand
    ShipCommand.command=ship_command
    try:
        from ..xp import podium_commands_v624 as podium
        podium.top3=top3
    except ImportError:
        app.add_handler(CommandHandler('d',partial(top3,service.xp)))
    app.add_handler(CommandHandler('dcover',partial(dcover,service.xp)))
    from .. import handlers
    for row in [('dcover','Change the top-three background')]:
        if not any(item[0]==row[0] for item in handlers.OWNER_ONLY):handlers.OWNER_ONLY.append(row)


def allowed(controller,update):
    from ..xp.w_cover import W_COVER_ADMIN_ID
    return bool(update.effective_user and update.effective_user.id==W_COVER_ADMIN_ID)


def d_banner_path(data_dir,chat_id):
    return Path(data_dir)/'xp'/'d_covers'/(str(int(chat_id))+'.jpg')


def read_banner(data_dir,chat_id):
    path=d_banner_path(data_dir,chat_id)
    try:
        if path.is_file() and not path.is_symlink() and 0<path.stat().st_size<=2_000_000:
            return path.read_bytes()
    except OSError:pass
    return None

async def dcover(controller,update,context):
    msg=update.effective_message;chat=update.effective_chat
    if not msg or not chat or chat.type not in ('group','supergroup'):return
    if not allowed(controller,update):
        await msg.reply_text('Only the authorized administrator may change this cover.',do_quote=False)
        return
    args=list(context.args or [])
    path=d_banner_path(controller.service.config.data_dir,chat.id)
    if path.is_symlink() or path.parent.is_symlink():
        return await msg.reply_text('Cover storage unavailable.',do_quote=False)
    if not args or args[0].lower()=='status':
        return await msg.reply_text('d cover: configured' if await asyncio.to_thread(read_banner,controller.service.config.data_dir,chat.id) else 'd cover: not configured',do_quote=False)
    if len(args)!=1:
        return await msg.reply_text('Use /dcover HTTPS_IMAGE_URL | remove | status',do_quote=False)
    if args[0].lower() in ('clear','remove','off'):
        await asyncio.to_thread(path.unlink,missing_ok=True)
        return await msg.reply_text('d cover removed',do_quote=False)
    try:
        from ..xp.card_assets_v6140 import _encode_visual_cover
        from ..xp.w_cover import _write_atomic
        from ..xp.xp_cover_manager import verify_cover
        link=await verify_cover(controller.service,args[0])
        data,_,status=await controller.service.web.bytes(link,limit=3_000_000)
        if status!=200 or not 100<=len(data)<=3_000_000:raise ValueError('image unavailable')
        encoded=await asyncio.to_thread(_encode_visual_cover,data)
        if len(encoded)>2_000_000:raise ValueError('cover too large')
        await asyncio.to_thread(_write_atomic,path,encoded)
        await msg.reply_text('d cover updated',do_quote=False)
    except (ValueError,PermissionError,OSError) as exc:
        LOG.warning('/dcover validation failure: %s',type(exc).__name__)
        await msg.reply_text('Use a direct public HTTPS JPG, PNG or WEBP image.',do_quote=False)
    except Exception as exc:
        LOG.warning('/dcover upload failure: %s',type(exc).__name__)
        await msg.reply_text('Cover temporarily unavailable.',do_quote=False)

async def top3(controller,update,context):
        # RANK44_REFERENCE_GLASS: existing routing, immutable reference plate.
        from ..rankings_glass_v62844.integration import top3
        return await top3(controller,update,context)

async def _member(service,chat_id,token):
    if token and _NAME.fullmatch(token):
        async with service.xp.db.db.execute(
            'SELECT user_id,name,username FROM xp_users WHERE chat_id=? AND username=? COLLATE NOCASE LIMIT 1',
            (chat_id,token[1:])) as cur:
            row=await cur.fetchone()
        if row:return dict(row)
        gc=getattr(service,'gc',None)
        if gc and gc.db.conn is not None:
            async with gc.db.lock:
                async with gc.db.conn.execute('SELECT user_id,name,username FROM gc_users WHERE chat_id=? AND username=? COLLATE NOCASE LIMIT 1',
                                             (chat_id,token[1:])) as cur:row=await cur.fetchone()
            if row:return dict(row)
    if token and token.isdecimal() and len(token)<=19:
        uid=int(token)
        if uid<=0:return None
        async with service.xp.db.db.execute('SELECT user_id,name,username FROM xp_users WHERE chat_id=? AND user_id=?',(chat_id,uid)) as cur:row=await cur.fetchone()
        if row:return dict(row)
        gc=getattr(service,'gc',None)
        if gc and gc.db.conn is not None:
            async with gc.db.lock:
                async with gc.db.conn.execute('SELECT user_id,name,username FROM gc_users WHERE chat_id=? AND user_id=?',(chat_id,uid)) as cur:row=await cur.fetchone()
            if row:return dict(row)
    return None

async def ship_command(self,update,context):
    msg=update.effective_message;chat=update.effective_chat
    if not msg or not chat or chat.type not in ('group','supergroup'):return
    if not self.s.gate.allow(('ship',chat.id,update.effective_user.id),2,30):return
    args=list(context.args or [])
    found=[]
    reply=getattr(msg,'reply_to_message',None)
    if reply and getattr(reply,'from_user',None) and not reply.from_user.is_bot:
        user=reply.from_user
        found.append({'user_id':user.id,'name':user.full_name,'username':user.username})
    if len(args)>2 or len(args)+len(found)!=2:
        return await msg.reply_text('Use /ship @user1 @user2 or reply with /ship @user.',do_quote=False)
    for token in args:
        row=await _member(self.s,chat.id,token)
        if not row:return await msg.reply_text('Participant not found. Use known @usernames or reply.',do_quote=False)
        found.append(row)
    if len(found)!=2 or int(found[0]['user_id'])==int(found[1]['user_id']):
        return await msg.reply_text('Choose two different participants.',do_quote=False)
    try:
        async with self.sem:
            portraits=await asyncio.gather(*(self.s.xp.avatar(r['user_id']) for r in found))
            names=[('@'+r['username'] if r.get('username') else r.get('name') or 'member') for r in found]
            from ..ship_cover_v6142 import load_ship_cover
            icon=await asyncio.to_thread(load_ship_cover,self.s.config.data_dir,chat.id)
            percent=_score(found[0]['user_id'],found[1]['user_id'])
            data=await asyncio.to_thread(render_ship,*names,*portraits,percent,icon)
            from ..xp.photo_delivery_v6132 import deliver_photo
            await deliver_photo(message=msg,bot=self.s.bot,chat_id=chat.id,
                      data=data,filename='ship_result.jpg',logger=LOG,label='ship')
    except Exception as exc:
        LOG.exception('/ship failed: %s',type(exc).__name__)
        await msg.reply_text('Ship preview is temporarily unavailable.',do_quote=False)
