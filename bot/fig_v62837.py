"""/fig: private-by-user group collection, durable manifest, bounded conversions.

Never reads media from another user's updates or another group. No changes to
voice, media, moderation or unrelated files. Works with python-telegram-bot 22.8.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import html
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from telegram import InputFile, InputSticker
from telegram.ext import CommandHandler, MessageHandler, filters

LOG = logging.getLogger('behanc.fig')
MAX_COUNT = 50
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
SESSION_SECONDS = 3 * 3600
VIDEO_BYTES = 256 * 1024
STATIC_BYTES = 512 * 1024
MIN_FREE_BYTES = 150 * 1024 * 1024
RENDER_REVISION = "v628373"
# Pipeline concurrency: 3 network operations, only one heavy encode at a time.
MAX_PIPELINE = 3


def active_group():
    """Fail closed. Never infer a group from the last update or a stale database."""
    allowed = os.getenv('MEDIAGUARD_ALLOWED_GROUP_IDS', '').strip()
    voice = os.getenv('VOICE_CHAT_ID', '').strip()
    if not re.fullmatch(r'-100\d{5,}', allowed):
        raise RuntimeError('Grupo principal não configurado com um único ID.')
    if voice and (not re.fullmatch(r'-100\d{5,}', voice) or int(voice) != int(allowed)):
        raise RuntimeError('Grupo principal e grupo da chamada não correspondem.')
    return int(allowed)


def parse_command(text):
    parts = (text or '').strip().split()
    if len(parts) < 2:
        return ('help', None)
    arg = parts[1].lower()
    if arg in ('cancelar', 'cancel', 'off'):
        return ('cancel', None)
    if arg in ('status', 'progresso'):
        return ('status', None)
    if arg in ('continuar', 'retomar'):
        return ('resume', None)
    if len(parts) != 2 or not arg.isdecimal() or not 1 <= int(arg) <= MAX_COUNT:
        return ('help', None)
    return ('start', int(arg))


def select_media(message):
    """(file_id, kind, size) or None; documents require recognized media MIME."""
    if getattr(message, 'photo', None):
        f = message.photo[-1]
        return (f.file_id, 'photo', getattr(f, 'file_size', 0) or 0)
    for attr, kind in (('video', 'video'), ('animation', 'video'), ('video_note', 'video')):
        f = getattr(message, attr, None)
        if f:
            return (f.file_id, kind, getattr(f, 'file_size', 0) or 0)
    doc = getattr(message, 'document', None)
    if doc:
        mime = (getattr(doc, 'mime_type', '') or '').lower()
        if mime in ('image/jpeg', 'image/png', 'image/webp', 'image/gif'):
            kind = 'video' if mime == 'image/gif' else 'photo'
        elif mime in ('video/mp4', 'video/webm', 'video/quicktime', 'video/x-matroska', 'video/x-msvideo'):
            kind = 'video'
        else:
            return None
        return (doc.file_id, kind, getattr(doc, 'file_size', 0) or 0)
    return None


def _db(db):
    conn = sqlite3.connect(db, timeout=15)
    conn.execute('PRAGMA busy_timeout=15000')
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('''CREATE TABLE IF NOT EXISTS fig_sessions (
        id TEXT PRIMARY KEY, group_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        username TEXT NOT NULL DEFAULT '', full_name TEXT NOT NULL DEFAULT '',
        target INTEGER NOT NULL, thread_id INTEGER,
        created REAL NOT NULL, updated REAL NOT NULL, state TEXT NOT NULL,
        pack TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '')''')
    conn.execute('''CREATE TABLE IF NOT EXISTS fig_items (
        session TEXT NOT NULL REFERENCES fig_sessions(id) ON DELETE CASCADE,
        message_id INTEGER NOT NULL, file_id TEXT NOT NULL, kind TEXT NOT NULL,
        file_size INTEGER NOT NULL, PRIMARY KEY(session,message_id))''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_fig_user ON fig_sessions(group_id,user_id,updated)')
    # The files returned by upload_sticker_file belong to a specific bot. Cache
    # them so /fig continuar does not reconvert or reupload accepted stickers.
    # Separate table keeps the original fig_items schema fully compatible.
    conn.execute('''CREATE TABLE IF NOT EXISTS fig_uploaded (
        session TEXT NOT NULL, message_id INTEGER NOT NULL, bot_id INTEGER NOT NULL,
        sticker_file_id TEXT NOT NULL,
        PRIMARY KEY(session,message_id,bot_id),
        FOREIGN KEY(session,message_id) REFERENCES fig_items(session,message_id) ON DELETE CASCADE
    )''')
    # A new renderer must not reuse uploads produced by an older renderer.
    # Preserve the previous file_id table for historical sessions/rollback.
    conn.execute('''CREATE TABLE IF NOT EXISTS fig_upload_quality (
        session TEXT NOT NULL, message_id INTEGER NOT NULL, bot_id INTEGER NOT NULL,
        renderer TEXT NOT NULL, PRIMARY KEY(session,message_id,bot_id),
        FOREIGN KEY(session,message_id) REFERENCES fig_items(session,message_id) ON DELETE CASCADE
    )''')
    return conn


def store(db, action, **kwargs):
    """SQLite operations in a thread; each stage is transactional."""
    with contextlib.closing(_db(db)) as c:
        now = time.time()
        # Do not discard complete/failed packs on expiration; only collection sessions.
        c.execute("UPDATE fig_sessions SET state='expired', updated=? WHERE state='collecting' AND created<?",
                  (now, now - SESSION_SECONDS))
        if action == 'active':
            rows = c.execute("SELECT DISTINCT group_id,user_id FROM fig_sessions WHERE state='collecting' AND created>=?",(now-SESSION_SECONDS,)).fetchall()
            c.commit()
            return {(int(g),int(u)) for g,u in rows}
        if action == 'start':
            group, user, target = kwargs['group'], kwargs['user'], kwargs['target']
            active_count = c.execute("SELECT COUNT(*) FROM fig_sessions WHERE group_id=? AND user_id<>? AND state IN ('collecting','processing')",(group,user)).fetchone()[0]
            if active_count >= 8:
                c.commit()
                return None
            c.execute("UPDATE fig_sessions SET state='cancelled',updated=? WHERE group_id=? AND user_id=? AND state='collecting'", (now, group, user))
            sid = secrets.token_hex(12)
            c.execute('''INSERT INTO fig_sessions(id,group_id,user_id,username,full_name,target,thread_id,created,updated,state)
                         VALUES(?,?,?,?,?,?,?,?,?,'collecting')''',
                      (sid, group, user, kwargs['username'], kwargs['name'], target, kwargs['thread'], now, now))
            c.commit()
            return sid
        if action == 'count':
            group, user = kwargs['group'], kwargs['user']
            rows = c.execute('''SELECT s.id,s.target,s.state,s.thread_id,COUNT(i.message_id),s.created,s.username,s.full_name,s.pack
                FROM fig_sessions s LEFT JOIN fig_items i ON i.session=s.id
                WHERE s.group_id=? AND s.user_id=? AND s.state IN ('collecting','processing','failed','done')
                GROUP BY s.id ORDER BY s.created DESC LIMIT 1''', (group, user)).fetchone()
            return rows
        if action == 'collect':
            group, user = kwargs['group'], kwargs['user']
            row = c.execute('''SELECT s.id,s.target,s.thread_id,COUNT(i.message_id) FROM fig_sessions s
                LEFT JOIN fig_items i ON i.session=s.id WHERE s.group_id=? AND s.user_id=? AND s.state='collecting'
                GROUP BY s.id ORDER BY s.created DESC LIMIT 1''', (group, user)).fetchone()
            if not row:
                return ('absent', 0, 0, None)
            sid, target, thread, count = row
            # A command in a forum topic must collect within the same topic.
            if thread != kwargs['thread']:
                return ('wrong_thread', count, target, sid)
            if count >= target:
                return ('full', count, target, sid)
            if kwargs['size'] > MAX_DOWNLOAD_BYTES:
                return ('too_large', count, target, sid)
            try:
                c.execute('INSERT INTO fig_items(session,message_id,file_id,kind,file_size) VALUES(?,?,?,?,?)',
                          (sid, kwargs['mid'], kwargs['fid'], kwargs['kind'], kwargs['size']))
            except sqlite3.IntegrityError:
                return ('duplicate', count, target, sid)
            count += 1
            c.execute("UPDATE fig_sessions SET updated=?, state=? WHERE id=?", (now, 'processing' if count == target else 'collecting', sid))
            c.commit()
            return ('ready' if count == target else 'added', count, target, sid)
        if action == 'cancel':
            cur = c.execute("UPDATE fig_sessions SET state='cancelled',updated=? WHERE group_id=? AND user_id=? AND state='collecting'", (now, kwargs['group'], kwargs['user']))
            changed = cur.rowcount
            c.commit()
            return bool(changed)
        if action == 'resume':
            row = c.execute('''SELECT id FROM fig_sessions WHERE group_id=? AND user_id=?
                     AND state IN ('processing','failed') ORDER BY created DESC LIMIT 1''', (kwargs['group'], kwargs['user'])).fetchone()
            if not row:
                return None
            c.execute("UPDATE fig_sessions SET state='processing',updated=?,error='' WHERE id=?", (now, row[0]))
            c.commit()
            return row[0]
        if action == 'snapshot':
            sid = kwargs['sid']
            row = c.execute('''SELECT id,group_id,user_id,username,full_name,target,thread_id,created,state,pack FROM fig_sessions WHERE id=?''', (sid,)).fetchone()
            if row is None:
                return None
            items = c.execute('SELECT message_id,file_id,kind,file_size FROM fig_items WHERE session=? ORDER BY message_id', (sid,)).fetchall()
            return (row, items)
        if action == 'uploads':
            records = c.execute('''SELECT u.message_id,u.sticker_file_id FROM fig_uploaded u
                JOIN fig_upload_quality q ON q.session=u.session AND q.message_id=u.message_id AND q.bot_id=u.bot_id
                WHERE u.session=? AND u.bot_id=? AND q.renderer=?''',
                (kwargs['sid'],kwargs['bot_id'],RENDER_REVISION)).fetchall()
            return {int(mid): fid for mid,fid in records}
        if action == 'save_upload':
            uploaded_id = kwargs['uploaded_id']
            if not isinstance(uploaded_id,str) or not uploaded_id or len(uploaded_id)>512 or any(ch.isspace() for ch in uploaded_id):
                raise ValueError('Telegram retornou um identificador de sticker inválido.')
            c.execute('''INSERT INTO fig_uploaded(session,message_id,bot_id,sticker_file_id)
                VALUES(?,?,?,?) ON CONFLICT(session,message_id,bot_id)
                DO UPDATE SET sticker_file_id=excluded.sticker_file_id''',
                (kwargs['sid'],kwargs['mid'],kwargs['bot_id'],uploaded_id))
            c.execute('''INSERT INTO fig_upload_quality(session,message_id,bot_id,renderer)
                VALUES(?,?,?,?) ON CONFLICT(session,message_id,bot_id)
                DO UPDATE SET renderer=excluded.renderer''',
                (kwargs['sid'],kwargs['mid'],kwargs['bot_id'],RENDER_REVISION))
            c.commit()
            return True
        if action == 'state':
            c.execute('UPDATE fig_sessions SET state=?,updated=?,pack=?,error=? WHERE id=?',
                      (kwargs['state'], now, kwargs.get('pack',''), kwargs.get('error','')[:300], kwargs['sid']))
            c.commit()
            return True
        if action == 'housekeeping':
            # Only drop old finished metadata; this database contains no tokens/media bytes.
            c.execute("DELETE FROM fig_sessions WHERE state IN ('done','cancelled','expired') AND updated<?", (now-45*86400,))
            c.commit()
            return True
        raise ValueError('Unknown store action')


def make_static(source, dest):
    """Proportional WEBP, tightly cropped to visible alpha (never black padded)."""
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = 45_000_000
    with Image.open(source) as raw:
        frame = ImageOps.exif_transpose(raw)
        frame.load()
        if getattr(frame, 'is_animated', False):
            raise ValueError('Animação requer conversão de vídeo.')
        frame = frame.convert('RGBA')
        # Crop only *actual transparency*. Dark/black content is never guessed
        # to be padding: removing it would destroy dark artwork.
        bounds = frame.getchannel('A').getbbox()
        if bounds is None:
            raise ValueError('A imagem enviada é completamente transparente.')
        frame = frame.crop(bounds)
        w, h = frame.size
        if not w or not h:
            raise ValueError('Imagem sem dimensões válidas.')
        # One side exactly 512, the other <=512; keep the original aspect ratio.
        if w >= h:
            target = (512, max(1, round(h * 512 / w)))
        else:
            target = (max(1, round(w * 512 / h)), 512)
        frame = frame.resize(target, Image.Resampling.LANCZOS)
        for q in (86, 75, 64, 50, 38):
            frame.save(dest, 'WEBP', quality=q, method=3, exact=True)
            if dest.stat().st_size <= STATIC_BYTES:
                return
    raise ValueError('Imagem não pôde ser reduzida ao limite do Telegram.')


async def probe_video(path):
    """Read-only ffprobe for alpha detection and output integrity."""
    proc = await asyncio.create_subprocess_exec(
        'ffprobe', '-v', 'error', '-show_entries',
        'stream=codec_name,width,height,codec_type:stream_tags=alpha_mode:format=duration',
        '-of', 'json', str(path), stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 8)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.communicate()
        raise RuntimeError('Não foi possível inspecionar o vídeo no tempo permitido.')
    if proc.returncode or not out:
        raise ValueError('Vídeo inválido ou formato incompatível.')
    return json.loads(out)


def _video_stream(probe):
    return next((v for v in probe.get('streams',[]) if v.get('codec_type')=='video'), {})


def _has_alpha(probe):
    stream = _video_stream(probe)
    tags = {str(k).lower():str(v) for k,v in stream.get('tags',{}).items()}
    return tags.get('alpha_mode')=='1'


async def make_video(source, dest):
    """True proportional VP9: no crop, no opaque pad; preserves source alpha."""
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        raise RuntimeError('FFmpeg e FFprobe são necessários para vídeos.')
    meta = await probe_video(source)
    src_video = _video_stream(meta)
    if not src_video:
        raise ValueError('Nenhum vídeo foi encontrado no arquivo.')
    # Native VP9 decoder can discard alpha. Force libvpx only when the input
    # actually declares an alpha plane; normal MP4 avoids unnecessary work.
    decode = ['-c:v','libvpx-vp9'] if src_video.get('codec_name')=='vp9' and _has_alpha(meta) else []
    # Do not manufacture opaque black margins. Telegram accepts rectangular
    # videos with either side 512 and the other <=512.
    vf = ('fps=18,scale=512:512:force_original_aspect_ratio=decrease:'
          'force_divisible_by=2:flags=lanczos,setsar=1,format=yuva420p')
    last_error = ''
    for crf, fps in ((39,18), (46,15), (53,12)):
        filt = vf.replace('fps=18',f'fps={fps}')
        cmd = ['ffmpeg','-hide_banner','-loglevel','error','-nostdin','-y',
               '-threads','2','-filter_threads','2', *decode, '-i',str(source),
               '-t','2.8','-vf',filt, '-an','-sn','-dn','-c:v','libvpx-vp9',
               '-threads','2','-b:v','0','-crf',str(crf),
               '-deadline','realtime','-cpu-used','7','-row-mt','1',
               '-pix_fmt','yuva420p','-auto-alt-ref','0', '-f','webm', str(dest)]
        def low_priority():
            try:os.nice(10)
            except OSError:pass
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                     stderr=asyncio.subprocess.PIPE,
                                                     preexec_fn=low_priority)
        try:
            _, err = await asyncio.wait_for(proc.communicate(),timeout=65)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            proc.kill()
            await proc.communicate()
            raise RuntimeError('Conversão de vídeo interrompida por limite de tempo.')
        if proc.returncode == 0 and dest.exists() and 0 < dest.stat().st_size <= VIDEO_BYTES:
            probe = await probe_video(dest)
            result = _video_stream(probe)
            w, h = int(result.get('width',0)), int(result.get('height',0))
            duration = float(probe.get('format',{}).get('duration',0) or 0)
            if (result.get('codec_name') == 'vp9' and max(w,h) == 512 and
                min(w,h) > 0 and max(w,h) <=512 and duration<=3.01 and
                not any(v.get('codec_type')=='audio' for v in probe.get('streams',[]))):
                if not _has_alpha(probe):
                    raise RuntimeError('O arquivo WebM perdeu o canal de transparência.')
                return
            raise RuntimeError('Vídeo convertido fora das especificações do Telegram.')
        last_error = (err or b'')[-240:].decode('utf-8',errors='replace')
        LOG.info('fig video attempt | rc=%s | bytes=%s | reason=%s',proc.returncode,
                 dest.stat().st_size if dest.exists() else 0,last_error[-130:])
    raise ValueError('O vídeo não coube no limite de 256 KB. Envie um vídeo mais curto ou simples.')


def sticker_short_name(session_id, bot_username):
    bot = bot_username.lstrip('@').lower()
    if not re.fullmatch('[a-z0-9_]{5,32}', bot):
        raise ValueError('Nome de usuário do bot não reconhecido.')
    suffix = '_by_' + bot
    prefix = 'fig812_' + session_id.lower()
    if len(prefix) + len(suffix) > 64:
        prefix = prefix[:64-len(suffix)].rstrip('_')
    result = prefix + suffix
    if len(result) > 64 or not re.fullmatch(r'[a-z][a-z0-9_]*_by_[a-z0-9_]+', result):
        raise ValueError('Não foi possível gerar o link do pacote.')
    return result


def mention(username, name, user_id):
    if username and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}', username):
        return '@' + html.escape(username)
    return '<a href="tg://user?id=%d">%s</a>' % (user_id, html.escape(name or 'Usuário'))


@dataclass
class FigurePack:
    bot: object
    db: Path
    max_active: int = 8

    def __post_init__(self):
        self._locks = {}
        self._tasks = set()
        self._running = {}
        self._jobs = asyncio.Semaphore(1)
        self._download = asyncio.Semaphore(3)
        self._encode = asyncio.Semaphore(1)
        self._upload = asyncio.Semaphore(3)
        self._last_housekeeping = 0.0
        # Ignore all ordinary group media in memory. SQLite is queried only for
        # users who actually opened /fig, including sessions restored on restart.
        self._participants = store(self.db,'active')

    async def action(self, action, **kwargs):
        return await asyncio.to_thread(store, self.db, action, **kwargs)

    def _allowed(self, update):
        chat = getattr(update, 'effective_chat', None)
        return bool(chat and getattr(chat, 'type', None) in ('group', 'supergroup') and chat.id == active_group())

    async def notify(self, chat_id, text, *, thread=None, parse_mode=None):
        kwargs = {'chat_id':chat_id, 'text':text}
        if thread is not None:
            kwargs['message_thread_id'] = thread
        if parse_mode:
            kwargs['parse_mode'] = parse_mode
        return await self.bot.send_message(**kwargs)

    async def command(self, update, context):
        try:
            if not self._allowed(update):
                return
        except RuntimeError as exc:
            LOG.error('fig config | %s',exc)
            return
        user = getattr(update, 'effective_user', None)
        msg = getattr(update, 'effective_message', None)
        if not user or not msg or getattr(user, 'is_bot', False):
            return
        group, uid = update.effective_chat.id, user.id
        thread = getattr(msg,'message_thread_id',None)
        kind, count = parse_command(msg.text or '')
        if kind == 'help':
            return await self.notify(group,'Use /fig 20 para criar um pacote. Máximo: 50.',thread=thread)
        if kind == 'cancel':
            changed = await self.action('cancel',group=group,user=uid)
            self._participants.discard((group,uid))
            return await self.notify(group,'Coleta cancelada.' if changed else 'Nenhuma coleta em andamento.',thread=thread)
        if kind == 'status':
            result = await self.action('count',group=group,user=uid)
            if not result:
                return await self.notify(group,'Nenhum pacote em andamento.',thread=thread)
            sid,target,state,src_thread,n,created,username,name,pack = result
            if state == 'done' and pack:
                text = 'Pacote: https://t.me/addstickers/' + pack
            elif state == 'failed':
                text = 'Não foi possível concluir. Use /fig continuar.'
            else:
                text = f'Recebidas {n} de {target}. ' + ('Processando pacote.' if state == 'processing' else 'Envie as demais mídias.')
            return await self.notify(group,text,thread=thread)
        if kind == 'resume':
            sid = await self.action('resume',group=group,user=uid)
            if not sid:
                return await self.notify(group,'Nenhum pacote para retomar.',thread=thread)
            self._schedule(sid)
            return await self.notify(group,'Retomando pacote.',thread=thread)
        # No more than 8 simultaneous collections in a group; cheap check.
        sid = await self.action('start',group=group,user=uid,target=count,
                               username=(getattr(user,'username',None) or ''),
                               name=(getattr(user,'full_name',None) or ''),thread=thread)
        if sid is None:
            return await self.notify(group,'Muitas solicitações em andamento. Tente novamente depois.',thread=thread)
        self._participants.add((group,uid))
        await self.notify(group,f'Envie {count} fotos ou vídeos neste grupo. Apenas seus envios serão aceitos.',thread=thread)

    async def media(self, update, context):
        try:
            if not self._allowed(update):
                return
        except RuntimeError:
            return
        user, msg = getattr(update,'effective_user',None), getattr(update,'effective_message',None)
        if not user or not msg or getattr(user,'is_bot',False):
            return
        item = select_media(msg)
        if not item:
            return
        fid, kind, size = item
        group, uid = update.effective_chat.id, user.id
        if (group,uid) not in self._participants:
            return
        lock = self._locks.setdefault((group, uid), asyncio.Lock())
        async with lock:
            outcome, n, target, sid = await self.action('collect',group=group,user=uid,mid=msg.message_id,
                                                        fid=fid,kind=kind,size=size,
                                                        thread=getattr(msg,'message_thread_id',None))
        if outcome in ('absent','ready'):
            self._participants.discard((group,uid))
        if outcome == 'too_large':
            return await self.notify(group,'O arquivo ultrapassa o limite de 20 MB.',thread=getattr(msg,'message_thread_id',None))
        if outcome == 'ready':
            await self.notify(group,'Mídias recebidas. Criando pacote.',thread=getattr(msg,'message_thread_id',None))
            self._schedule(sid)

    def _schedule(self, sid):
        if sid in self._running and not self._running[sid].done():
            return
        t = asyncio.create_task(self._build(sid), name='fig:'+sid[:8])
        self._running[sid] = t
        self._tasks.add(t)
        def finished(task):
            self._tasks.discard(task)
            if self._running.get(sid) is task:
                self._running.pop(sid,None)
        t.add_done_callback(finished)

    async def _build(self, sid):
        async with self._jobs:
            snapshot = await self.action('snapshot',sid=sid)
            if not snapshot:
                return
            row, items = snapshot
            _,group,uid,username,name,target,thread,created,state,existing = row
            if len(items) != target or group != active_group():
                await self.action('state',sid=sid,state='failed',error='Sessão incompleta ou grupo alterado.')
                return
            try:
                usage = shutil.disk_usage(self.db.parent)
                if usage.free < MIN_FREE_BYTES:
                    raise RuntimeError('Espaço insuficiente para converter as mídias.')
                bot_info = await self.bot.get_me()
                botname = bot_info.username
                # A Telegram file_id is scoped to the bot that uploaded it.
                # Do not reuse uploads across bot-token migrations.
                bot_id = int(bot_info.id)
                pack = sticker_short_name(sid,botname)
                # Resolve uncertain state first, rather than creating a duplicate set.
                try:
                    found = await self.bot.get_sticker_set(pack)
                except Exception as exc:
                    msg = str(exc).lower()
                    if not any(x in msg for x in ('stickerset_invalid','sticker set not found','not found','invalid sticker set')):
                        raise
                else:
                    if len(found.stickers) == target:
                        await self._finish(sid,group,uid,username,name,thread,pack,target)
                    else:
                        raise RuntimeError('Existe um pacote incompleto. Verifique /fig status.')
                    return
                existing_uploads = await self.action('uploads',sid=sid,bot_id=bot_id)
                with tempfile.TemporaryDirectory(prefix='mg_fig_',dir=str(self.db.parent)) as tmp:
                    folder = Path(tmp)
                    limit = asyncio.Semaphore(MAX_PIPELINE)
                    async def process_one(index, item):
                        mid,file_id,kind,size = item
                        fmt = 'static' if kind == 'photo' else 'video'
                        cached = existing_uploads.get(mid)
                        if cached:
                            return InputSticker(sticker=cached,format=fmt,emoji_list=['🙂'])
                        # Bound total in-flight downloads, encodes and uploads,
                        # while overlapping networking with a single CPU encode.
                        async with limit:
                            src = folder / ('source_%03d' % index)
                            dest = folder / ('sticker_%03d.%s' % (index, 'webp' if kind=='photo' else 'webm'))
                            try:
                                async with self._download:
                                    tg_file = await self.bot.get_file(file_id)
                                    actual = getattr(tg_file,'file_size',None)
                                    if actual and actual > MAX_DOWNLOAD_BYTES:
                                        raise ValueError('Arquivo excede 20 MB.')
                                    await asyncio.wait_for(tg_file.download_to_drive(custom_path=str(src)),timeout=100)
                                if src.stat().st_size > MAX_DOWNLOAD_BYTES:
                                    raise ValueError('Arquivo excede 20 MB.')
                                async with self._encode:
                                    if kind == 'photo':
                                        await asyncio.to_thread(make_static,src,dest)
                                    else:
                                        await make_video(src,dest)
                                src.unlink(missing_ok=True)
                                async with self._upload:
                                    with dest.open('rb') as stream:
                                        uploaded = await self.bot.upload_sticker_file(
                                            user_id=uid, sticker=InputFile(stream,filename=dest.name),
                                            sticker_format=fmt, read_timeout=90, write_timeout=90,
                                            connect_timeout=25, pool_timeout=30)
                                upload_id = getattr(uploaded,'file_id',None)
                                if not isinstance(upload_id,str) or not upload_id:
                                    raise RuntimeError('Telegram não retornou file_id válido.')
                                await self.action('save_upload',sid=sid,mid=mid,bot_id=bot_id,uploaded_id=upload_id)
                                return InputSticker(sticker=upload_id,format=fmt,emoji_list=['🙂'])
                            finally:
                                src.unlink(missing_ok=True)
                                dest.unlink(missing_ok=True)
                    jobs = [asyncio.create_task(process_one(i,item)) for i,item in enumerate(items)]
                    try:
                        # gather preserves original sticker ordering, even when
                        # network uploads complete out of order.
                        stickers = await asyncio.gather(*jobs)
                    except BaseException:
                        for job in jobs:
                            if not job.done():job.cancel()
                        await asyncio.gather(*jobs,return_exceptions=True)
                        raise
                    # Every inputsticker.sticker is now a Telegram-hosted string;
                    # the create request no longer includes multipart media.
                    if not all(isinstance(st.sticker,str) for st in stickers):
                        raise RuntimeError('Formato interno do pacote inválido.')
                    created = await self.bot.create_new_sticker_set(user_id=uid,name=pack,title='812',
                                                          stickers=stickers,sticker_type='regular',
                                                          read_timeout=180,write_timeout=90,
                                                          connect_timeout=25,pool_timeout=30)
                    if created is not True:
                        raise RuntimeError('Telegram não confirmou a criação do pacote.')
                await self._finish(sid,group,uid,username,name,thread,pack,target)
            except asyncio.CancelledError:
                await self.action('state',sid=sid,state='failed',error='Processamento interrompido.')
                raise
            except Exception as exc:
                LOG.exception('fig failed | sid=%s | group=%s',sid[:8],group)
                await self.action('state',sid=sid,state='failed',error=f'{type(exc).__name__}: {exc}')
                try:
                    await self.notify(group,'Não foi possível criar o pacote. Use /fig continuar.',thread=thread)
                except Exception:
                    __import__('bot.behanc_v62862.reporting', fromlist=('swallowed',)).swallowed('bot/fig_v62837.py:592')

    async def _finish(self, sid, group, uid, username, name, thread, pack, target):
        await self.action('state',sid=sid,state='done',pack=pack)
        who = mention(username,name,uid)
        text = f'{who}, seu pacote 812 está pronto.\nhttps://t.me/addstickers/{pack}'
        await self.notify(group,text,thread=thread,parse_mode='HTML')


def install(app, service, handlers=None):
    """Register without wrapping or replacing existing media or voice handlers."""
    folder = Path(service.config.data_dir)
    folder.mkdir(parents=True,exist_ok=True)
    worker = FigurePack(app.bot,folder/'fig_v62837.sqlite3')
    app.bot_data['behanc_fig_v62837'] = worker
    # Publish the command without editing the shared handlers.py source.
    try:
        from .handlers import COMMON
        if not any(name == 'fig' for name, _ in COMMON):
            COMMON.append(('fig', 'Criar pacote 812 com fotos e vídeos'))
    except ImportError:
        LOG.warning('fig | command menu entry unavailable')
    app.add_handler(CommandHandler('fig', worker.command), group=0)
    media_filter = (filters.ChatType.GROUPS &
                    (filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.VIDEO_NOTE | filters.Document.ALL))
    # The single-group ingress guard registered at -10000 runs before this.
    app.add_handler(MessageHandler(media_filter, worker.media), group=-10)
    LOG.info('fig | registered, group isolated')
    return worker
