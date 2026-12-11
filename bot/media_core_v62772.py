"""BEHANC 6.27.72: bounded observation and conservative call-state protections.

Never acquires a second MTProto session, sends Telegram messages, retries
unknown outcomes, changes codecs/frame rates or reads secrets into reports.
"""
from __future__ import annotations

import asyncio
import atexit
from collections import Counter, deque
from datetime import datetime, timezone
import functools
import hashlib
import importlib.metadata
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import sys
import threading
import time

LOG = logging.getLogger('media_guard.mg72')
LOGGER_NAME = 'media_guard.mg72'
_EVENT_LIMIT = 6000
_INSTALLED = False
_MONITOR = None


def _bounded_int(name, default, low, high):
    try: return max(low, min(high, int(os.environ.get(name, str(default)))))
    except (ValueError, TypeError, OverflowError): return default


def _category(logger, text):
    # No raw user text/URL or source file path is persisted.
    name = str(logger).lower()
    value = str(text or '').lower()
    # The project's central ErrorIndex logs categories under a generic logger.
    # Parse category labels transiently but never store the original message.
    for label, category in (('music_playback','music'), ('music_request','music'),
                            ('screen_item','screen_video'), ('screen_broadcast','screen_video'),
                            ('content_quiz','quiz'), ('delete_network','moderation_delete'),
                            ('telegram_update','telegram_network'), ('content_philosophy','publications_news')):
        if label in value: return category
    if 'voice' in name or 'mtproto' in name: return 'voice_mtproto'
    if 'screen' in name or 'ffmpeg' in name or 'video' in name: return 'screen_video'
    if 'music' in name or 'play' in name: return 'music'
    if 'quiz' in name or 'poll' in name: return 'quiz'
    if 'chess' in name: return 'chess'
    if 'trs' in name or 'translat' in name or 'ocr' in name: return 'translation_ocr'
    if 'xp' in name or 'render' in name or 'activity' in name: return 'rendering_xp'
    if 'delete' in name or 'moderation' in name: return 'moderation_delete'
    if 'db' in name or 'sqlite' in name: return 'database'
    if 'http' in name or 'telegram' in name: return 'telegram_network'
    if 'automation' in name or 'news' in name or 'rss' in name: return 'publications_news'
    if 'perf' in name: return 'performance'
    return 'runtime_other'


def _issue_kind(message):
    # Only a controlled name, never the raw exception message.
    value = str(message or '').lower()
    names = [('shellerror','native_shell_error'), ('remotecallerror','native_rpc_error'),
             ('timeout','timeout'), ('connecterror','connection_error'),
             ('floodwait','rate_limit'), ('retryafter','rate_limit'),
             ('chatnotfound','chat_unavailable'), ('chat not found','chat_unavailable'),
             ('not found','not_found'), ('invalid','invalid_input'),
             ('permission','permissions'), ('denied','permissions'),
             ('js_runtime','js_runtime_missing'), ('failed','failure'),
             ('error','error'), ('slow ','slow'), ('warning','warning')]
    for needle, name in names:
        if needle in value: return name
    return 'warning'


class _LogCapture(logging.Handler):
    def __init__(self, monitor):
        super().__init__(level=logging.WARNING)
        self.monitor = monitor

    def emit(self, record):
        if record.name.startswith(LOGGER_NAME): return
        # Never store raw exception strings, args, stack, URLs, message content.
        try:
            # Formatting is transient; only short controlled labels survive.
            msg = record.getMessage()[:768]
            entry = {'ts': round(record.created, 3), 'type': 'log',
                     'area': _category(record.name, msg),
                     'severity': record.levelname if record.levelname in ('WARNING','ERROR','CRITICAL') else 'WARNING',
                     'issue': _issue_kind(msg),
                     'source': re.sub(r'[^a-zA-Z0-9_.]', '', record.name)[:80]}
            self.monitor.put(entry)
        except Exception:
            pass


class DiagnosticMonitor:
    """One bounded writer thread; never blocks Telegram handlers or RTP loops."""
    def __init__(self, folder, *, max_queue=_EVENT_LIMIT):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        try: os.chmod(self.folder, 0o700)
        except OSError: pass
        self.q = queue.Queue(maxsize=max_queue)
        self.snapshot_file = self.folder / 'summary.json'
        self.events_file = self.folder / 'events.jsonl'
        self.counts = Counter()
        self.issue_counts = Counter()
        self.recent = deque(maxlen=25)
        self.lock = threading.Lock()
        self.dropped = 0
        self.stopped = threading.Event()
        self._handler = _LogCapture(self)
        self.writer = None
        self.interval = 15

    def put(self, event):
        if not isinstance(event, dict): return
        # Pass through only known, low-entropy fields. Extra tool data is not trusted.
        allowed = {'ts', 'type', 'area', 'severity', 'issue', 'source', 'stage', 'duration_ms',
                   'status', 'lag_ms', 'rss_mb', 'cpu_one_core', 'worker_alive',
                   'worker_connected', 'worker_generation', 'voice_cooldown',
                   'cpu_count', 'video_profile', 'video_fps'}
        clean = {key: value for key, value in event.items() if key in allowed and
                 (value is None or isinstance(value, (str, int, float, bool)))}
        for key in ('source', 'stage', 'status', 'area', 'issue'):
            if key in clean:
                clean[key] = re.sub(r'[^a-zA-Z0-9_.-]', '', str(clean[key]))[:85]
        clean.setdefault('ts', round(time.time(), 3))
        try: self.q.put_nowait(clean)
        except queue.Full:
            with self.lock: self.dropped += 1

    def _rotate(self):
        try:
            if self.events_file.exists() and self.events_file.stat().st_size >= 3_000_000:
                for n in range(3, 0, -1):
                    src = self.folder / ('events.jsonl.' + str(n))
                    dst = self.folder / ('events.jsonl.' + str(n+1))
                    if n == 3: src.unlink(missing_ok=True)
                    elif src.exists(): os.replace(src, dst)
                os.replace(self.events_file, self.folder / 'events.jsonl.1')
        except OSError: pass

    def _summary(self):
        with self.lock:
            return {'version': '6.27.72', 'generated_at': datetime.now(timezone.utc).isoformat(),
                    'categories': dict(self.counts.most_common(50)),
                    'issues': dict(self.issue_counts.most_common(100)),
                    'recent': list(self.recent), 'dropped': self.dropped}

    def _atomic_snapshot(self):
        payload = self._summary()
        temp = self.snapshot_file.with_suffix('.json.tmp')
        with temp.open('w', encoding='utf8') as file:
            json.dump(payload, file, ensure_ascii=False, indent=2)
            file.flush()
        try: os.chmod(temp, 0o600)
        except OSError: pass
        os.replace(temp, self.snapshot_file)

    def _worker(self):
        last_flush = time.monotonic()
        file = None
        try:
            while not self.stopped.is_set() or not self.q.empty():
                try: event = self.q.get(timeout=0.4)
                except queue.Empty: event = None
                if event:
                    if file is None:
                        self._rotate()
                        file = self.events_file.open('a', encoding='utf8')
                        try: os.chmod(self.events_file, 0o600)
                        except OSError: pass
                    file.write(json.dumps(event, separators=(',', ':'), ensure_ascii=True)+'\n')
                    if file.tell() >= 3_000_000:
                        file.flush(); file.close(); file = None
                        self._rotate()
                    key = str(event.get('area', 'unknown'))
                    issue = key + '/' + str(event.get('issue') or event.get('stage') or event.get('status') or 'event')
                    with self.lock:
                        self.counts[key] += 1
                        if event.get('severity') in ('ERROR', 'CRITICAL', 'WARNING') or event.get('type') == 'failure':
                            self.issue_counts[issue] += 1
                            self.recent.append({'ts': event['ts'], 'category': key,
                                                'issue': str(event.get('issue') or event.get('stage') or 'event')})
                if time.monotonic() - last_flush >= self.interval:
                    if file:
                        file.flush()
                        file.close(); file = None
                    self._atomic_snapshot()
                    last_flush = time.monotonic()
            if file: file.flush()
            self._atomic_snapshot()
        finally:
            if file: file.close()

    def start(self):
        if self.writer is not None: return
        self.writer = threading.Thread(target=self._worker, name='mg72_diagnostic_writer', daemon=True)
        self.writer.start()
        logging.getLogger().addHandler(self._handler)

    def close(self):
        logging.getLogger().removeHandler(self._handler)
        self.stopped.set()
        if self.writer: self.writer.join(timeout=4)


def emit(area, stage, started=None, *, ok=True, kind='ok', **values):
    mon = _MONITOR
    if mon is None: return
    evt = {'type': 'stage' if ok else 'failure', 'area': area,
           'stage': stage, 'status': kind if not ok else 'ok'}
    if not ok: evt['issue'] = kind
    if started is not None:
        evt['duration_ms'] = max(0, round(1000*(time.monotonic() - started), 1))
    evt.update(values)
    mon.put(evt)


def _patch_async(cls, name, area, *, return_error_state=False):
    original = getattr(cls, name, None)
    if not callable(original) or not asyncio.iscoroutinefunction(original): return False
    if getattr(original, '_mg72_instrumented', False): return True

    @functools.wraps(original)
    async def measured(self, *args, **kwargs):
        started = time.monotonic()
        try:
            result = await original(self, *args, **kwargs)
            if return_error_state and getattr(self, 'state', None) == 'error':
                emit(area, name, started, ok=False, kind='internal_error')
            else:
                emit(area, name, started)
            return result
        except asyncio.CancelledError:
            emit(area, name, started, ok=False, kind='cancelled')
            raise
        except Exception as exc:
            emit(area, name, started, ok=False, kind=type(exc).__name__)
            raise
    measured._mg72_instrumented = True
    setattr(cls, name, measured)
    return True


def _install_call_policy():
    from .voice_process import VoiceProcessDriver
    original = VoiceProcessDriver.__init__
    if not getattr(original, '_mg72_policy', False):
        @functools.wraps(original)
        def guarded_init(self, *args, **kwargs):
            original(self, *args, **kwargs)
            # The former eager stale-idle video recycle was observed before
            # ShellError and can add large startup delays. Opt-in only.
            if os.getenv('MG72_EAGER_IDLE_RECYCLE', '0').strip() != '1':
                self.idle_video_refresh = 10 ** 12
        guarded_init._mg72_policy = True
        VoiceProcessDriver.__init__ = guarded_init
    _patch_async(VoiceProcessDriver, '_rpc', 'voice_mtproto')
    _patch_async(VoiceProcessDriver, '_recycle_unlocked', 'voice_mtproto')


def _install_music_metrics():
    from .music_media import MusicMedia
    from .music import Music
    from .screen import Screen
    for method in ('lookup', 'download_voice', 'download'):
        _patch_async(MusicMedia, method, 'music')
    for method in ('enqueue', '_prepare_current', '_recover_audio'):
        _patch_async(Music, method, 'music', return_error_state=method=='_prepare_current')
    for method in ('_play_with_profile', '_broadcast'):
        _patch_async(Screen, method, 'screen_video')


def _ensure_js_runtime():
    # Normal launchers and PRoot child processes may have noninteractive PATH.
    # Only add trusted existing system directories, never download executables.
    candidates = ['/usr/local/bin', '/usr/bin', '/root/.deno/bin']
    path = os.environ.get('PATH', '')
    ordered = [p for p in candidates if Path(p).is_dir()]
    for item in path.split(os.pathsep):
        if item and item not in ordered: ordered.append(item)
    os.environ['PATH'] = os.pathsep.join(ordered)
    deno = shutil.which('deno')
    node = shutil.which('node')
    try: ejs = importlib.metadata.version('yt-dlp-ejs')
    except importlib.metadata.PackageNotFoundError: ejs = None
    LOG.info('MG72 EJS runtime | deno=%s node=%s ejs=%s', bool(deno), bool(node), bool(ejs))
    emit('music', 'js_environment', ok=bool(ejs and (deno or node)), kind='runtime_unavailable')


async def _sample_loop(service):
    try:
        last = time.monotonic()
        while True:
            await asyncio.sleep(30)
            now = time.monotonic()
            lag = max(0, now-last-30)
            last = now
            data = {'lag_ms': round(lag*1000, 1)}
            try:
                import resource
                data['rss_mb'] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024, 2)
            except Exception: pass
            driver = getattr(getattr(service, 'voice', None), 'driver', None)
            if driver is not None:
                # Read cached values only; never make native RPC or MTProto calls.
                try:
                    data['worker_alive'] = bool(driver.alive)
                    data['worker_connected'] = bool(driver.connected)
                    data['worker_generation'] = int(getattr(driver, '_generation', 0))
                    data['voice_cooldown'] = int(driver.budget.wait)
                    resource = getattr(driver, 'telemetry', {}) or {}
                    cpu = resource.get('cpu_percent_one_core')
                    if isinstance(cpu, (int,float)): data['cpu_one_core'] = round(cpu, 1)
                except (AttributeError, ValueError, TypeError): pass
            emit('runtime', 'heartbeat', **data)
    except asyncio.CancelledError: raise


def install(service, app=None):
    global _INSTALLED, _MONITOR
    if _INSTALLED: return False
    # The path is managed by the service and remains outside its media folders.
    folder = Path(service.config.log_dir) / 'diagnostics_v62772'
    monitor = DiagnosticMonitor(folder)
    monitor.start()
    atexit.register(monitor.close)
    _MONITOR = monitor
    _INSTALLED = True
    _ensure_js_runtime()
    _install_call_policy()
    _install_music_metrics()
    task = asyncio.create_task(_sample_loop(service), name='mg72_readonly_health_monitor')
    service._mg72_task = task
    service._mg72_diagnostics = monitor
    LOG.info('MG72 installed | log_diagnostics=on | singleton=1 | idle_recycle=opt_in | streaming_unchanged=1')
    return True


async def _native_media_fault_probe(engine, request):
    """One bounded local FFmpeg read after a native failure; never changes playback.

    This runs only on a failed native play, on a regular file already admitted
    under the data folder. Do not probe progressive HTTP spools or URLs.
    """
    op = request.get('op')
    path = request.get('path')
    if op not in ('play_audio', 'play_video') or not isinstance(path, str) or '://' in path:
        return
    try:
        root = Path(engine.root).resolve()
        media = Path(path).resolve(strict=True)
        if not media.is_relative_to(root) or not media.is_file() or media.stat().st_size == 0:
            return
        if media.stat().st_size > 4*1024**3: return
        from .call_media import probe_media
        meta = await asyncio.wait_for(probe_media(media), 5)
        streams = meta.get('streams', [])
        present = any(s.get('codec_type') == 'audio' for s in streams)
        logging.warning('MG72 NATIVE PROBE | op=%s audio_track=%s video_track=%s',
                        op, int(present), int(any(s.get('codec_type') == 'video' for s in streams)))
        if not present:
            return
        cmd = ['ffmpeg','-nostdin','-hide_banner','-loglevel','error',
               '-protocol_whitelist','file,pipe','-i',str(media), '-map','0:a:0',
               '-t','0.25','-vn','-sn','-ac','2','-ar','48000','-f','s16le','pipe:1']
        proc = await asyncio.create_subprocess_exec(*cmd,stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
        try:
            raw,_ = await asyncio.wait_for(proc.communicate(), 5)
        except asyncio.TimeoutError:
            proc.kill();await proc.wait()
            logging.warning('MG72 NATIVE PROBE | op=%s pcm_result=timeout',op)
            return
        logging.warning('MG72 NATIVE PROBE | op=%s pcm_result=%s',op,
                        'ok' if proc.returncode == 0 and len(raw)>=9600 else 'failed')
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logging.warning('MG72 NATIVE PROBE | op=%s error_type=%s', op, type(exc).__name__[:40])


def install_native(native_class):
    """Child-process-only hook; records error stage WITHOUT exception text/secrets."""
    original = getattr(native_class, 'execute', None)
    if not asyncio.iscoroutinefunction(original): return False
    if getattr(original, '_mg72_native', False): return False

    @functools.wraps(original)
    async def native_execute(self, request):
        op = str(request.get('op', 'unknown'))
        t0 = time.monotonic()
        try:
            result = await original(self, request)
            logging.info('MG72 NATIVE | op=%s status=ok elapsed_ms=%d',
                         op if op in {'play_audio','play_video','join','silence','leave','pause','resume','probe','volume'} else 'other',
                         round(1000*(time.monotonic()-t0)))
            return result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Function names and module basenames reveal a failing stage without
            # leaking media URLs, file paths, Telegram tokens or session strings.
            import traceback
            frames = traceback.extract_tb(exc.__traceback__)
            stages = '/'.join((re.sub('[^a-zA-Z0-9_.-]', '', Path(frame.filename).stem)[:20]
                               + ':' + re.sub('[^a-zA-Z0-9_]', '', frame.name)[:32]
                               for frame in frames[-5:]))[:240]
            logging.error('MG72 NATIVE | op=%s error_type=%s stage_stack=%s elapsed_ms=%d',
                          op if op in {'play_audio','play_video','join','silence','leave','pause','resume','probe','volume'} else 'other',
                          type(exc).__name__[:50], stages,
                          round(1000*(time.monotonic()-t0)))
            if type(exc).__name__ == 'ShellError' and op in ('play_audio', 'play_video'):
                task = getattr(self, '_mg72_fault_probe_task', None)
                if task is None or task.done():
                    self._mg72_fault_probe_task = asyncio.create_task(
                        _native_media_fault_probe(self, request), name='mg72_local_ffmpeg_fault_probe')
            raise
    native_execute._mg72_native = True
    native_class.execute = native_execute
    return True
