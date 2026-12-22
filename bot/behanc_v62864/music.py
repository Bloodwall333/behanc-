"""Track-scoped skip, protected native RPCs and cover-bearing Telegraph previews."""
from __future__ import annotations
import asyncio
import ast
from dataclasses import replace
import hashlib
import html
import inspect
import io
import json
import logging
from pathlib import Path
import shutil
import time
import textwrap
from urllib.parse import parse_qs, urlsplit
from .search import SELECTED, canonical
from ..music_telegraph_v6140 import page as telegraph_page
from .pins import TrackPins
from .play95 import PlayControl

LOG = logging.getLogger('behanc.music64')


def can_optimize_cleanup(music, method):
    """Never replace an unreviewed function or a later installed wrapper."""
    if not getattr(type(music),'_behanc64_fast_cleanup',False):
        return False
    expected = getattr(type(music),'_behanc64_cleanup_ast',None)
    fn = getattr(method,'__func__',method)
    if not expected or hasattr(fn,'__wrapped__'):
        return False
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        if len(tree.body)!=1 or not isinstance(tree.body[0],ast.AsyncFunctionDef):
            return False
        actual = hashlib.sha256(ast.dump(tree.body[0],include_attributes=False).encode()).hexdigest()
        return actual==expected
    except (OSError,TypeError,SyntaxError,IndentationError):
        return False


async def wait_tick(music, seconds):
    event = getattr(music, '_behanc64_event', None)
    if event is None:
        return await asyncio.sleep(seconds)
    try:
        await asyncio.wait_for(event.wait(), seconds)
    except asyncio.TimeoutError:
        pass
    event.clear()


def validated_jpeg(raw):
    from PIL import Image, ImageOps
    if len(raw) > 4_000_000:
        raise ValueError('cover exceeds processing bound')
    with Image.open(io.BytesIO(raw)) as im:
        if im.width * im.height > 12_000_000 or max(im.size) > 4096 or min(im.size) < 100:
            raise ValueError('cover dimensions refused')
        im.verify()
    with Image.open(io.BytesIO(raw)) as im:
        out = io.BytesIO()
        im = ImageOps.exif_transpose(im).convert('RGB')
        im.thumbnail((1280,1280))
        im.save(out, 'JPEG', quality=90, optimize=True)
        return out.getvalue()


def neutral_cover():
    """Telegraph cover when a track has none: the kit's record on the wine canvas."""
    from ..ui import kit as k
    from ..ui.cards import _vinyl
    img = k.canvas(600, 960)
    size = 420
    img.paste(_vinyl(size), (90, 90), k.round_mask(size, size, 40))
    k.kicker(img, (580, 262), "no cover")
    k.draw_text(img, (576, 346), "behanc", k.font("bold", 84), k.TEXT, tracking=-2.5)
    k.draw_text(img, (580, 396), "music", k.font("medium", 30), k.TEXT_2)
    return k.encode(img)


class Music:
    def __init__(self, runtime, store, search):
        self.r, self.db, self.search = runtime, store, search
        self.m = runtime.s.music
        self.voice = runtime.s.voice
        self.native_lock = asyncio.Lock()
        self.tasks = set()
        self.retired = []
        self.patches = []
        self.last_skip = None
        self.closed = False
        self.prefetch = None
        self.drivers = set()
        self.page_lock = asyncio.Lock()
        self.pages = {}
        self.names = {}          # user id -> first name, filled when they ask for a song
        self.last_page = 0.0
        self.pins=TrackPins(runtime,self.m,self.task)
        self.control=PlayControl(self)
        self.m._behanc64_event = asyncio.Event()
        self.m._behanc64_retired = self.retired

    def patch(self, obj, name, value):
        before = getattr(obj, name)
        setattr(obj, name, value)
        self.patches.append((obj, name, before, value))
        return before

    def task(self, coro, name):
        job = asyncio.create_task(coro, name=name)
        self.tasks.add(job)
        def done(t):
            self.tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc:
                    self.r.index.capture(name, exc, self.m.chat_id)
        job.add_done_callback(done)
        return job

    async def drain_retired(self):
        pending, self.retired[:] = list(self.retired), []
        for folder in pending:
            p = Path(folder)
            root = Path(self.r.s.config.data_dir).resolve()
            if p.is_symlink() or p.resolve().parent != root or not p.name.startswith('music_'):
                continue
            await asyncio.to_thread(shutil.rmtree, p, True)

    def integrate(self):
        m = self.m
        original_lookup = m.media.lookup
        async def lookup(query, requester=0, **kw):
            chosen = SELECTED.get()
            if chosen is not None and canonical(query) == canonical(chosen.url):
                from ..music_media import safe_meta_url
                safe_meta_url(chosen.url)
                return replace(chosen, requester=requester)
            from .soundcloud98 import resolve_shortlink
            query = await resolve_shortlink(query)
            return await original_lookup(query, requester=requester, **kw)
        self.patch(m.media, 'lookup', lookup)
        original_skip = m.skip
        async def skip():
            track = m.current
            if track is None:
                return await original_skip()
            if self.last_skip is track:
                return
            self.last_skip = track
            await original_skip()
            m._behanc64_event.set()
            # No pause here: a paused ntgcalls source can carry its muted state
            # into the next track. The old audio simply plays until the swap.
        self.patch(m, 'skip', skip)
        original_finish=m._finish
        async def finish():
            old=m.current
            try:
                return await original_finish()
            finally:
                if old is not None:
                    await self.control.finished(old)
                self.pins.schedule_tick()
        self.patch(m,'_finish',finish)

        self.protect_driver(self.voice.driver)
        if callable(getattr(self.voice, 'step', None)):
            original_step = self.voice.step
            async def step(*args, **kwargs):
                try:
                    return await original_step(*args, **kwargs)
                finally:
                    # The native driver is normally created on the first
                    # voice step, AFTER this extension was installed.
                    self.protect_driver(self.voice.driver)
            self.patch(self.voice, 'step', step)
        original_cleanup = m._cleanup
        async def cleanup():
            driver = self.voice.driver
            if driver is not None and id(driver) not in self.drivers:
                # Unknown injected drivers keep their original safe cleanup.
                return await original_cleanup()
            # Cancel backoff/preparation promptly. Native calls below them are
            # shielded above and remain governed by their original deadline.
            current = asyncio.current_task()
            jobs = []
            for field in ('_audio_recover_task', '_prepare'):
                job = getattr(m, field, None)
                if job and job is not current and not job.done():
                    job.cancel()
                    jobs.append(job)
            if jobs:
                await asyncio.gather(*jobs, return_exceptions=True)
            m._audio_recover_task = None
            m._prepare = None
            folder, m._folder = m._folder, None
            if folder and folder not in self.retired:
                # Delete only AFTER a confirmed native source replacement.
                self.retired.append(folder)
        if can_optimize_cleanup(m,original_cleanup):
            self.patch(m,'_cleanup',cleanup)
            self.cleanup_mode = 'optimized'
        else:
            self.cleanup_mode = 'preserved'
        LOG.info('MG64 compatibility | cleanup=%s | original_source_preserved=1',self.cleanup_mode)
        self.previous_announce = self.patch(m._telegraph, 'announce', self.announce)
        original_prepare=m._prepare_current
        async def prepare(track):
            # Timed lyrics run in the background WHILE audio is downloading.
            self.control.prefetch(track)
            return await original_prepare(track)
        self.patch(m,'_prepare_current',prepare)
        self.install_prefetch()
        try:
            from ..behanc_v62863 import runtime as maintenance
            if '_behanc64_retired' not in maintenance.FIELDS:
                maintenance.FIELDS += ('_behanc64_retired',)
        except ImportError:
            pass

    def protect_driver(self, driver):
        if driver is None or id(driver) in self.drivers:
            return
        if not all(callable(getattr(driver, n, None)) for n in ('play_audio','silence','pause')):
            return
        for name in ('play_audio','silence'):
            original = getattr(driver, name)
            def wrap(fn, operation):
                async def protected(*args, **kwargs):
                    async def perform():
                        async with self.native_lock:
                            return await fn(*args, **kwargs)
                    work = asyncio.create_task(perform(), name='behanc64_native_' + operation)
                    try:
                        result = await asyncio.shield(work)
                    except asyncio.CancelledError:
                        while not work.done():
                            try:
                                await asyncio.shield(work)
                            except asyncio.CancelledError:
                                continue
                            except Exception:
                                break
                        if not work.cancelled() and work.exception():
                            self.r.index.capture('music.native_completion', work.exception(), self.m.chat_id)
                        raise
                    self.task(self.drain_retired(), 'behanc64_retired_audio')
                    return result
                return protected
            self.patch(driver, name, wrap(original, name))
        self.drivers.add(id(driver))

    def install_prefetch(self):
        # Music._maybe_prefetch is the single prefetcher; a second one doubled
        # yt-dlp load and starved ffmpeg (audible stutter).
        return
        m = self.m
        # Respect a previously installed prefetch manager rather than running
        # two background downloads of the same next track.
        if any('prefetch' in k.lower() and v is not None for k,v in vars(m).items()):
            return
        from .prefetch import Prefetch
        pf = self.prefetch = Prefetch(m)
        self.patch(m.media,'download_voice',pf.download)
        for field in ('enqueue','_prepare_current'):
            original = getattr(m,field)
            def wrap(fn):
                async def scheduled(*args,**kwargs):
                    try:
                        return await fn(*args,**kwargs)
                    finally:
                        pf.schedule()
                return scheduled
            self.patch(m,field,wrap(original))
        original_stop = m.stop
        async def stop():
            try:
                return await original_stop()
            finally:
                await pf.close()
        self.patch(m,'stop',stop)

    async def enqueue(self, track, chat):
        self.m.check_group(chat, voice=True)
        token = SELECTED.set(track)
        try:
            result = await self.m.enqueue(track.url, track.requester, chat)
        finally:
            SELECTED.reset(token)
        self.m._behanc64_event.set()
        actual=result[0] if isinstance(result,tuple) and result else None
        if actual is not None:self.control.prefetch(actual)
        return result

    async def cover(self, track):
        extra = self.search.art.get(canonical(track.url), ())
        values = [track.thumbnail, *extra[:1]]
        page = canonical(track.url)
        if page and 'youtube.com/' in page:
            vid = parse_qs(urlsplit(page).query)['v'][0]
            values.extend(['https://i.ytimg.com/vi/'+vid+'/hqdefault.jpg',
                           'https://i.ytimg.com/vi/'+vid+'/maxresdefault.jpg'])
        values.extend(extra[1:])
        from ..web import public_url
        # Known provider CDN URLs need no PIL re-encode. Avoid a multi-MB
        # thumbnail download/decoding while the Android CPU is streaming PCM.
        for url in dict.fromkeys(x for x in values if isinstance(x,str) and x):
            try:
                p=urlsplit(url)
                host=(p.hostname or '').lower()
                trusted=(host in ('i.ytimg.com','img.youtube.com','i1.sndcdn.com','i2.sndcdn.com')
                         or (host.startswith('i') and host.endswith('.ytimg.com')))
                if (p.scheme=='https' and p.username is None and p.password is None
                    and p.port in (None,443) and trusted and public_url(url)
                    and p.path.lower().endswith(('.jpg','.jpeg','.png','.webp'))):
                    return b'',url
            except ValueError:pass
        deadline = time.monotonic()+4
        for url in dict.fromkeys(x for x in values if isinstance(x,str) and x):
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                break
            if not url.startswith('https://') or not public_url(url):
                continue
            try:
                async with asyncio.timeout(min(3,remaining)):
                    raw, _, _ = await self.r.s.web.bytes(url, limit=4_000_000)
                jpeg = await asyncio.to_thread(validated_jpeg, raw)
                return jpeg, url
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.r.index.capture('music.cover_candidate', type(exc).__name__, self.m.chat_id)
        return await asyncio.to_thread(neutral_cover), ''

    def context(self, track):
        """(requester name when known, next queued track): no request, never waits."""
        queue = getattr(self.m,'queue',None)
        return self.names.get(track.requester,''), queue[0] if queue else None

    async def asked_by(self, track):
        """The requester's name, also after a restart or for a mix; '' when Telegram can't say."""
        uid = int(track.requester or 0)
        if uid > 0 and uid not in self.names:
            from ..native_avatar_v62881 import real_name
            name, _ = await real_name(self.r.bot,self.m.chat_id,uid)
            if name not in ('member','deleted account'):
                self.remember(uid,name)
        return self.names.get(uid,'')

    def remember(self, uid, name):
        if uid and name:
            self.names[int(uid)] = str(name)[:64]
            while len(self.names) > 256:
                self.names.pop(next(iter(self.names)))

    async def page(self, track):
        async with self.page_lock:
            requester, up_next = await self.asked_by(track), self.context(track)[1]
            key = (track.url,track.title,track.duration,requester,getattr(up_next,'url',None))
            cached = self.pages.get(key)
            if cached and time.monotonic()-cached[0] < 3600:
                return cached[1]
            if self.m.current is not track or self.closed:
                return ''
            # Flat search often supplies thumbnails[] without thumbnail.
            # Hydrate only this selected track; never substitute another song.
            if not track.thumbnail and not self.search.art.get(canonical(track.url)):
                candidate = {'url':canonical(track.url),'source':track.source,
                    'title':track.title,'artist':track.artist,'duration':track.duration}
                if candidate['url'] and track.source=='SoundCloud':
                    try:
                        async with asyncio.timeout(6):
                            await self.search.resolve(candidate,track.requester,self.m.media.max_duration)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.r.index.capture('music.cover_metadata',exc,self.m.chat_id)
            _,image_url = await self.cover(track)
            if not image_url:
                raise ValueError('no validated public cover for this selected track')
            if self.m.current is not track or self.closed:
                return ''
            pause = max(0,2.5-(time.monotonic()-self.last_page))
            if pause:
                await asyncio.sleep(pause)
            if self.m.current is not track or self.closed:
                return ''
            self.last_page = time.monotonic()
            pub = self.r.s.xp.publisher
            def has_cover(nodes):
                if not isinstance(nodes,list):
                    return False
                return any(isinstance(n,dict) and (
                    n.get('tag')=='img' and n.get('attrs',{}).get('src')==image_url or
                    has_cover(n.get('children'))) for n in nodes)
            async with asyncio.timeout(45):
                token = await pub.access_token()
                result = await pub.request('createPage', {'access_token':token,'return_content':'true',
                    **telegraph_page(track,image_url,requester,up_next)})
                page_url = result.get('url','')
                parsed = urlsplit(page_url)
                if (parsed.scheme!='https' or parsed.hostname!='telegra.ph' or parsed.username
                        or parsed.port not in (None,443) or not parsed.path.strip('/')):
                    raise ValueError('Telegraph returned an invalid page URL')
                if not has_cover(result.get('content')):
                    checked = await pub.request('getPage',{'path':parsed.path.lstrip('/'),
                                                          'return_content':'true'})
                    if not has_cover(checked.get('content')):
                        raise ValueError('Telegraph did not confirm the embedded cover')
            self.pages[key] = (time.monotonic(),page_url)
            while len(self.pages)>32:
                self.pages.pop(next(iter(self.pages)))
            return page_url

    async def announce(self, track, *, record=True):
        if self.m.current is not track or self.closed or self.m._request_skip:
            return
        if record and self.db.db is not None:
            self.task(self.db.call('history',self.m.chat_id,track.url,track.title),
                      'play95_track_history')
        # Publish one usable panel as soon as PLAY starts; do not wait for
        # large artwork, Telegraph rate limits or cover verification.
        await self.control.playback_started(track)
        try:
            message=await self.control.new_card(track)
        except asyncio.CancelledError:raise
        except Exception as exc:
            self.r.index.capture('play95.card',exc,self.m.chat_id)
            return
        if message is None:return
        # Pin the stable message_id immediately, in parallel with Telegraph.
        # The same message is edited in place when the Telegraph banner is ready.
        self.task(self.pins.bind(track,message),'play95_fast_pin')
        try:
            url=await self.page(track)
            if not url or self.m.current is not track or self.closed or self.m._request_skip:return
            await self.control.set_page(track,url)
        except asyncio.CancelledError:raise
        except Exception as exc:
            # Never send a second status/error message. The first Track card
            # remains usable with its original YouTube/SoundCloud URL.
            LOG.info('music page skipped, the card keeps the source link | %s: %s',type(exc).__name__,exc)

    async def close(self):
        self.closed = True
        notices = list(getattr(self.m,'_announcements',()))
        for job in notices:
            job.cancel()
        await asyncio.gather(*notices,return_exceptions=True)
        # Do not cancel the native media worker as part of extension shutdown.
        await self.pins.close()
        await self.control.close()
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
        if self.prefetch:
            await self.prefetch.close()
        for obj, name, before, after in reversed(self.patches):
            if getattr(obj, name) is after:
                setattr(obj, name, before)
