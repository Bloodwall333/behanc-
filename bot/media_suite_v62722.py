"""Media Guard v6.27.22: bounded YouTube collections and command diagnostics.

Safe by construction: media URLs go only to the existing guarded yt-dlp
worker; no arbitrary shell, cookie/credential transfer, or transcoding change.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import shutil
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

LOG = logging.getLogger('media_guard.media_suite')
YT_HOSTS = {'youtube.com','www.youtube.com','m.youtube.com','music.youtube.com','youtu.be'}
VIDEO_ID = re.compile(r'^[A-Za-z0-9_-]{11}$')
LIST_ID = re.compile(r'^[A-Za-z0-9_-]{2,140}$')


def is_collection(url):
    """YouTube playlist/mix only, never treat plain watch URLs as a playlist."""
    if not isinstance(url, str) or not url.startswith('https://'):
        return False
    try:
        parsed = urlsplit(url)
        valid_port = parsed.port in (None,443)
    except ValueError:
        return False
    if (parsed.hostname or '').lower() not in YT_HOSTS or parsed.username or parsed.password or not valid_port:
        return False
    ids = parse_qs(parsed.query).get('list', [])
    return bool(ids and LIST_ID.fullmatch(ids[0]))


def video_url(entry):
    """Accept public video IDs only; never trust extractor-provided internal URLs."""
    if not isinstance(entry, dict):
        return None
    identifier = str(entry.get('id') or '')
    if not VIDEO_ID.fullmatch(identifier):
        candidate = entry.get('url') or entry.get('webpage_url') or ''
        if isinstance(candidate,str) and candidate.startswith('https://'):
            parsed = urlsplit(candidate)
            if (parsed.hostname or '').lower() not in YT_HOSTS:
                return None
            identifier = parse_qs(parsed.query).get('v',[''])[0] if parsed.path != '/watch' else parse_qs(parsed.query).get('v',[''])[0]
            if (parsed.hostname or '').lower()=='youtu.be': identifier = parsed.path.lstrip('/').split('/')[0]
    return 'https://www.youtube.com/watch?v=' + identifier if VIDEO_ID.fullmatch(identifier) else None


def _limit():
    try: return max(1,min(12,int(os.getenv('MG_COLLECTION_ITEMS','8'))))
    except (ValueError,TypeError): return 8


async def resolve_collection(url, *, max_items=None):
    """Metadata-only bounded enumeration; does not download videos."""
    from .music_media import command, source_query, MusicError
    source_query(url)
    if not is_collection(url):
        raise MusicError('Informe uma URL de playlist ou mix público do YouTube com list=.')
    maximum = min(_limit(),int(max_items or _limit()))
    args = ['--ignore-config','--flat-playlist','--dump-single-json',
            '--skip-download','--playlist-end',str(maximum),
            '--socket-timeout','12','--no-warnings','--',url]
    raw = await command(args,timeout=75)
    if len(raw)>2_500_000:
        raise MusicError('Metadados da playlist excederam o limite seguro.')
    try: data=json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise MusicError('Não foi possível ler os metadados da playlist.') from exc
    if not isinstance(data,dict):
        raise MusicError('A fonte não retornou uma playlist válida.')
    entries=data.get('entries')
    if not isinstance(entries,list):
        raise MusicError('A fonte não expôs os vídeos da playlist ou mix.')
    out=[]; seen=set()
    for item in entries[:maximum]:
        uri=video_url(item)
        if uri and uri not in seen:
            seen.add(uri); out.append((uri,item))
    if not out:
        raise MusicError('Nenhum vídeo público identificável na playlist.')
    title=str(data.get('title') or 'YouTube playlist')[:110]
    return title,out


def track_from_flat(item,url,requester,max_duration):
    from .music_media import Track
    try: duration=int(float(item.get('duration') or 0))
    except (ValueError,TypeError,OverflowError): return None
    if not 1<=duration<=max_duration: return None
    title=str(item.get('title') or 'YouTube video')[:160]
    artist=str(item.get('channel') or item.get('uploader') or 'YouTube')[:110]
    thumb=item.get('thumbnail') or ''
    from .web import public_url
    if not isinstance(thumb,str) or not public_url(thumb): thumb=''
    return Track(title,artist,duration,url,thumb,'YouTube',requester)


async def queue_collection(music,url,requester,chat_id):
    """Queue atomically, with safe caps and no modification of audio quality."""
    from .music_media import MusicError
    music.check_group(chat_id,voice=True)
    if getattr(music.s,'screen',None) and music.s.screen.busy:
        raise MusicError('Há uma transmissão /screen ativa. Use /screen stop antes.')
    maximum=min(_limit(),8)
    title,items=await resolve_collection(url,max_items=maximum)
    # Avoid downloading any media before queueing, and never claim an inaccessible item.
    async def prepare(pair):
        uri,item=pair
        track=track_from_flat(item,uri,requester,music.media.max_duration)
        if track: return track
        try:
            return await asyncio.wait_for(music.media.lookup(uri,requester),timeout=80)
        except asyncio.CancelledError: raise
        except (Exception,):
            LOG.info('Collection entry omitted: unavailable metadata')
            return None
    # Bound concurrent provider metadata requests to avoid triggering YouTube limits.
    batch=[]
    for offset in range(0,len(items),2):
        batch.extend(await asyncio.gather(*(prepare(entry) for entry in items[offset:offset+2])))
    valid=[track for track in batch if track is not None]
    if not valid:
        raise MusicError('A playlist não possui faixas públicas compatíveis com o limite de duração.')
    await music.s.db.ensure_group(chat_id)
    async with music.lock:
        pending=15-len(music.queue)
        per_user=8-sum(t.requester==requester for t in music.queue)
        add=valid[:max(0,min(pending,per_user,8))]
        if not add:
            raise MusicError('Fila lotada ou limite de 8 faixas pendentes por solicitante.')
        owner=getattr(music.s,'call_owner',None)
        if owner:
            music._lease_generation=await owner.claim('music')
        position=len(music.queue)+(1 if music.current else 0)+1
        music.queue.extend(add)
    return title, len(add), position, len(valid)-len(add)



def install_music_lookup_recovery():
    """On YouTube name-search timeout, use one bounded SoundCloud lookup.

    Does not substitute an explicitly requested URL. Native bestaudio is
    unchanged, and provider 403/429/challenge errors are not retried.
    """
    from .music_media import MusicMedia, command, source_query
    from .music_reliability_v577 import MusicProviderError
    previous=MusicMedia.lookup
    if getattr(previous,'_mg62722',False): return

    async def lookup(self,query,requester=0):
        try:
            return await previous(self,query,requester)
        except MusicProviderError as exc:
            if (exc.code != 'TIMEOUT' or not isinstance(query,str) or
                query.startswith(('https://','http://')) or
                os.getenv('MG_MUSIC_FALLBACK_SOUNDCLOUD','1') != '1'):
                raise
            source_query(query)  # validate exactly as original
            LOG.info('Named music search timed out; trying one SoundCloud metadata lookup')
            try:
                raw=await command(['--ignore-config','--no-playlist',
                    '--dump-single-json','--skip-download','--socket-timeout','10',
                    '--','scsearch3:'+query.strip()],timeout=25)
                if len(raw)>2_500_000:raise ValueError('metadata limit')
                info=json.loads(raw)
                from .media_upgrade_v578 import select_music
                candidate=select_music(info,query,requester,self.max_duration)
                if candidate is not None:return candidate
            except asyncio.CancelledError:raise
            except Exception as fallback_exc:
                LOG.info('Fallback music lookup unavailable: %s',type(fallback_exc).__name__)
            # Surface initial timeout rather than claiming an unrelated result.
            raise exc

    lookup._mg62722=True
    MusicMedia.lookup=lookup


def install_screen_collection():
    """Delegate each playlist video to unchanged screen_sources playback engine."""
    from .link_media import LinkMedia, LinkMediaError
    previous=LinkMedia.screen_sources
    if getattr(previous,'_mg62722',False): return

    async def screen_sources(self,url,folder,notify,*,fast=False,mega_selection=None):
        if not self.screen or mega_selection is not None or not is_collection(url):
            async for result in previous(self,url,folder,notify,fast=fast,mega_selection=mega_selection):
                yield result
            return
        title,items=await resolve_collection(url,max_items=min(_limit(),self.max_items))
        LOG.info('YT SCREEN INVENTORY | entries=%d',len(items))
        await notify({'stage':'collection','total_items':len(items),'title':title})
        successes=0
        for index,(uri,_) in enumerate(items,1):
            part=Path(folder)/f'yt_playlist_{index:03d}'
            part.mkdir(parents=True,exist_ok=True)
            async def progress(event,idx=index):
                await notify(dict(event,item_index=idx,total_items=len(items)))
            try:
                # Use original extractor per URL; original quality/FPS/codec path.
                async for result in previous(self,uri,part,progress,fast=False,mega_selection=None):
                    successes+=1
                    yield result
            except asyncio.CancelledError: raise
            except Exception as exc:
                LOG.warning('YT SCREEN ITEM FAILED | index=%s | type=%s',index,type(exc).__name__)
                await notify({'stage':'item_skipped','item_index':index,'total_items':len(items),
                              'reason':type(exc).__name__})
        LOG.info('YT SCREEN SUMMARY | playable=%d candidates=%d',successes,len(items))
        if not successes:
            raise LinkMediaError('Nenhum vídeo da playlist pôde ser preparado; verifique restrições da origem.')

    screen_sources._mg62722=True
    LinkMedia.screen_sources=screen_sources


PLAY_HELP=('PLAY | GUIA\n'
    '/play nome da música: pesquisa e adiciona 1 faixa\n'
    '/play https://www.youtube.com/playlist?list=...: adiciona até 8 vídeos à fila\n'
    '/play https://www.youtube.com/watch?v=...&list=RD...: reconhece mixes\n'
    '/queue: fila atual; /nowplaying: faixa ativa\n'
    '/skip: próxima; /pause e /resume: controle\n'
    'Fontes públicas somente. A qualidade do áudio original é preservada em bestaudio.\n'
    'Faixas indisponíveis, live, privadas ou acima do limite serão ignoradas.')
SCREEN_HELP=('SCREEN | GUIA\n'
    '/screen HTTPS_URL: vídeo, álbum ou página pública\n'
    '/screen https://www.youtube.com/playlist?list=...: sequência de vídeos\n'
    '/screen https://www.youtube.com/watch?v=...&list=RD...: mix\n'
    '/screen status | panel | next | pause | resume | stop\n'
    '/screen forward 10 | back 10 | seek 01:30\n'
    '/screen upload: enviar MP4 no privado\n'
    'A fila respeita os limites originais de armazenamento, duração e rede.\n'
    'A sequência usa os mesmos codecs, bitrate configurado, resolução e FPS do /screen.')


def install_suite(handlers,app):
    from telegram.ext import CommandHandler
    from .handlers import protected, safe_reply
    install_screen_collection()
    install_music_lookup_recovery()

    @protected
    async def playhelp(self,update,context):
        await safe_reply(update.effective_message,PLAY_HELP)

    @protected
    async def screenhelp(self,update,context):
        await safe_reply(update.effective_message,SCREEN_HELP)

    @protected
    async def playlistinfo(self,update,context):
        args=list(context.args or [])
        if len(args)!=1 or not is_collection(args[0]):
            raise ValueError('Use /playlistinfo https://www.youtube.com/playlist?list=...')
        self.s.music.check_group(update.effective_chat.id)
        title,items=await resolve_collection(args[0])
        await safe_reply(update.effective_message,
            f'PLAYLIST | {title}\nIdentificados: {len(items)} (limite {_limit()})\n'
            'Use /play URL para música ou /screen URL para vídeos.\n'
            'Disponibilidade depende da região e do provedor.')

    @protected
    async def musicdiag(self,update,context):
        import importlib.metadata
        self.s.music.check_group(update.effective_chat.id)
        try: version=importlib.metadata.version('yt-dlp')
        except importlib.metadata.PackageNotFoundError: version='não instalado'
        from .music_reliability_v577 import runtime_args
        runtime='Node' if '--js-runtimes' in runtime_args('youtube') else ('Deno' if shutil.which('deno') else 'automático/ausente')
        await safe_reply(update.effective_message,
            'MUSIC | DIAGNÓSTICO LOCAL\n'
            f'yt-dlp: {version}\n'
            f'FFmpeg: {"OK" if shutil.which("ffmpeg") else "AUSENTE"}\n'
            f'FFprobe: {"OK" if shutil.which("ffprobe") else "AUSENTE"}\n'
            f'JS: {runtime}\n'
            f'Fila: {len(self.s.music.queue)} itens\n'
            'Rede, restrições e disponibilidade não são verificadas neste comando.')

    @protected
    async def medialimits(self,update,context):
        await safe_reply(update.effective_message,
            'MEDIA | LIMITES DE ORIGEM\n'
            'SourceUnavailable: transfer limit significa arquivo maior que o teto autorizado pelo módulo.\n'
            'Para mídia pública grande, use /download ou /screen com endereço compatível.\n'
            'Não é falha de codec nem de FPS; não é seguro remover o limite de rede.\n'
            'Veja também /playhelp, /screenhelp e /errors.')

    from .handlers import COMMON
    for entry in [('playhelp','Guia de música e playlists'),
                  ('screenhelp','Guia de transmissão e vídeos'),
                  ('playlistinfo','Informações da playlist do YouTube'),
                  ('musicdiag','Diagnóstico local da música'),
                  ('medialimits','Explica limites seguros de mídia')]:
        if entry[0] not in {name for name,_ in COMMON}:COMMON.append(entry)

    for name,handler in [('playhelp',playhelp),('screenhelp',screenhelp),
                         ('playlistinfo',playlistinfo),('musicdiag',musicdiag),
                         ('medialimits',medialimits)]:
        app.add_handler(CommandHandler(name,handler.__get__(handlers,type(handlers))))
    LOG.info('MediaSuite 6.27.22: playlist/mix recognition and diagnostics active')


async def enqueue_compatible(music, query, requester, chat_id):
    """Drop-in replacement for MusicEngine.enqueue, preserving the caller's UI.

    Existing music_request output code expects (track, position). Playlist
    entries are queued by the existing music engine and the displayed track
    is only a harmless summary object, not a playable media entry.
    """
    # MG40_MEDIA_RECOVERY: public SoundCloud sets use a separate audio-only route.
    from .soundcloud_v62840 import request_url, enqueue as enqueue_soundcloud
    if request_url(query):
        return await enqueue_soundcloud(music, query, requester, chat_id)
    if not is_collection(query):
        return await music.enqueue(query, requester, chat_id)
    title, added, position, skipped = await queue_collection(
        music, query, requester, chat_id)
    from types import SimpleNamespace
    return SimpleNamespace(
        title=(title[:110] + f' | {added} faixas adicionadas'),
        artist=(f'{skipped} ignoradas' if skipped else 'Playlist do YouTube'),
        source='YouTube playlist', duration=0), position
