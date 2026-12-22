"""Media Guard's optional, single-group music player and Telegram audio sender.

One authenticated MTProto companion is shared with the existing voice controller.
All public group commands are rate limited and all file downloads are bounded.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import time
from collections import deque
from contextlib import ExitStack
from pathlib import Path

from .music_telegraph_v6140 import MusicTelegraph
from .music_media import MusicError, MusicMedia, Track, duration_label, filename_text
from .music_reliability_v577 import MusicProviderError
from html import escape as escaped
from .workload import media_slot
from .audio_watch_v62748 import PCMFlowWatch

LOG = logging.getLogger('media_guard.music')


from .mg115_audio_health import DecoderHealth  # MG115_AUDIO_WATCH

class Music:
    def __init__(self, service, media=None):
        self._mg115_audio = DecoderHealth()
        self.s = service
        self.media = media or MusicMedia(service.web,
            max_duration=self._env_int('MUSIC_MAX_DURATION_SECONDS', 1200, 60, 7200),
            max_mb=self._env_int('MUSIC_MAX_MB', 45, 5, 48))
        self.queue = deque()
        self._announcements = set()
        self._telegraph = MusicTelegraph(service)
        self.current: Track | None = None
        self.state = 'idle'
        self.last_error = ''
        self.lock = asyncio.Lock()
        self._outbound = asyncio.Semaphore(1)
        self._prepare = None
        self._folder = None
        self._previous_mode = None
        self._run = True
        self._started = 0.0
        self._played = 0.0
        self._pause_at = 0.0
        self._request_skip = False
        self._limit = self._env_int('MUSIC_PLAY_LIMIT_SECONDS', 0, 0, 7200)
        self._duration = 0
        self._lease_generation = None
        # MG_AUDIO_RECOVERY_62730: recovery metadata never leaves this Music instance.
        self._audio_file = None
        self._audio_resume_pending = False
        self._audio_recover_task = None
        self._audio_recover_attempts = 0
        # MG51: uma recuperacao autenticada por faixa. Sem ciclos de replay.
        self._audio_recover_limit = self._env_int('MG51_MAX_AUDIO_REPLAYS', 1, 0, 1)
        self._mg51_telemetry_notice_at = 0.0
        self._mg51_last_recovery_at = 0.0
        self._mg51_recover_reason = ''
        self._audio_recover_after = 0.0
        self._mg48_pcm_watch = PCMFlowWatch()
        self._voice_missing_since = 0.0
        # MG20NOV: detached next-track download; the native call is never opened twice.
        self._next_prefetch_task = None
        self._next_prefetch_track = None
        self._next_prefetch_folder = None
        self._unmute_task = None
        self._last_unmute_attempt = 0.0
        # MG70_MUSIC_COMPAT: audio watchdog state
        from .audio_continuity_v62770 import AudioOnlyGuard
        self._mg70_audio_guard = AudioOnlyGuard()
        # Existing voice supervisor may need 45s+ to negotiate rejoin.
        self._voice_grace_seconds = self._env_int('MG_MUSIC_VOICE_GRACE_SECONDS', 150, 3, 300)
        # MG34_QUEUE_AUDIO_CONTINUITY: read-only audio feed observation.
        self._mg34_audio_sample = None
        self._mg34_missing_since = 0.0
        self._mg34_stall_since = 0.0

    @staticmethod
    def _env_int(key, default, minimum, maximum):
        raw = int(os.environ.get(key, default))
        if not minimum <= raw <= maximum:
            raise ValueError(f'{key} must be between {minimum} and {maximum}.')
        return raw

    @property
    def chat_id(self):
        return self.s.voice.cfg.chat_id

    async def load(self):
        row = await self.s.db.query('''SELECT limit_seconds FROM music_prefs
            WHERE chat_id=?''', (self.chat_id,), one=True)
        if row:
            self._limit = row['limit_seconds']

    def check_group(self, chat_id, *, voice=False):
        if not self.chat_id or self.chat_id != chat_id:
            raise MusicError('music commands are available only in the configured voice group')
        if voice and not self.s.voice.cfg.ready:
            raise MusicError('configure VOICE_API_ID, VOICE_API_HASH and VOICE_SESSION_STRING first')

    async def enqueue(self, query, requester, chat_id):
        from .play_epoch_v629473 import require_fresh as _mg473_fresh
        _mg473_epoch = _mg473_fresh(self)  # MG47_PLAY_EPOCH
        self.check_group(chat_id, voice=True)
        if getattr(self.s, 'screen', None) and self.s.screen.busy:
            raise MusicError('a video is streaming in the call\n\nuse /screen stop first')
        async with self.lock:
            if len(self.queue) >= 15:
                raise MusicError('queue is full rn (15 waiting)')
            if sum(1 for t in self.queue if t.requester == requester) >= 3:
                raise MusicError('u already got 3 tracks waiting...')
        lookup_started = time.monotonic()
        track = await self.media.lookup(query, requester)
        _mg473_fresh(self, _mg473_epoch)
        LOG.info('play_lookup_s=%.3f', time.monotonic()-lookup_started)
        # The legacy voice controller stores its mode with a groups FK.
        await self.s.db.ensure_group(chat_id)
        async with self.lock:
            _mg473_fresh(self, _mg473_epoch)
            if len(self.queue) >= 15:
                raise MusicError('queue is full rn (15 waiting)')
            if sum(1 for t in self.queue if t.requester == requester) >= 3:
                raise MusicError('u already got 3 tracks waiting...')
            owner = getattr(self.s, 'call_owner', None)
            if owner:
                self._lease_generation = await owner.claim('music')
            # MG34: append-only, never pause or replace the active stream.
            _mg473_fresh(self, _mg473_epoch)
            self.queue.append(track)
            position = len(self.queue) + (1 if self.current else 0)
            from .extras_v79 import note_play
            note_play(self.s, chat_id, track)
            if self.current and self.state == 'playing':
                LOG.info('MG34 QUEUE | append_only=1 | active=preserved | pending=%d',len(self.queue))
        return track, position

    def _elapsed(self):
        if self.state not in ('playing', 'paused'):
            return 0
        end = self._pause_at if self.state == 'paused' else time.monotonic()
        return max(0.0, self._played + end - self._started)

    def _play_duration(self, track):
        length = track.duration if track.duration > 0 else self.media.max_duration  # unknown: the file's EOF ends it
        return min(length, self._limit) if self._limit else length

    async def set_limit(self, seconds):
        if not 0 <= seconds <= 7200:
            raise MusicError('music limit must be 0 (unlimited per track) or 1-120 minutes')
        async with self.lock:
            self._limit = seconds
            await self.s.db.execute('''INSERT INTO music_prefs (chat_id, limit_seconds)
                VALUES (?, ?) ON CONFLICT(chat_id) DO UPDATE SET limit_seconds=excluded.limit_seconds''',
                (self.chat_id, seconds))
        return seconds

    def status(self):
        if not self.current:
            return f'Music · Idle · Queued: {len(self.queue)} · Limit: {duration_label(self._limit) if self._limit else "full track"}'
        # Give /queue an accurate "Next" preparation status without probing the network.
        next_state = 'none'
        if self.queue:
            next_state = 'queued'
            if self._next_prefetch_task is not None:
                next_state = 'loading'
                if self._next_prefetch_task.done():
                    try:
                        next_state = 'ready' if self._next_prefetch_task.result() is not None else 'retry_on_play'
                    except (asyncio.CancelledError, Exception):
                        next_state = 'retry_on_play'
        return (f'Music · {self.state.title()}\n{self.current.title} — {self.current.artist}\n'
                f'{duration_label(self._elapsed())}{self._length_text(self.current, " / {}", self._play_duration(self.current))}\n'
                f'Queued: {len(self.queue)} | Next: {next_state} | Source: {self.current.source}')

    @staticmethod
    def _length_text(track, form, seconds=None):
        """Nothing at all while the length of a pasted link is still unknown."""
        return form.format(duration_label(seconds or track.duration)) if track.duration > 0 else ''

    def queue_text(self):
        rows = [self.status(), '', 'Up next']
        rows.extend(f'{idx}. {track.title[:70]} — {track.artist[:45]}{self._length_text(track, " ({})")}'
                    for idx, track in enumerate(list(self.queue)[:15], 1))
        return '\n'.join(rows + ([] if self.queue else ['Queue empty.']))[:3900]

    async def pause(self):
        from .behanc_consolidated.music import change_pause
        if not await change_pause(self, resume=False):
            raise MusicError("the current track changed or can't be paused")

    async def resume(self):
        from .behanc_consolidated.music import change_pause
        if not await change_pause(self, resume=True):
            raise MusicError("the current track changed or can't be resumed")

    async def volume(self, percent):
        if not 1 <= percent <= 200:
            raise MusicError('use /volume 1-200')
        if not self.s.voice.connected or not self.s.voice.driver:
            raise MusicError('not in the call rn')
        await self.s.voice.driver.volume(self.chat_id, percent)

    async def skip(self):
        if not self.current:
            raise MusicError('nothing playing rn')
        self._request_skip = True

    async def stop(self):
        self.queue.clear()
        self._request_skip = True
        await self._discard_prefetch()
        if not self.current:
            self._request_skip = False
            await self._restore_mode()
            owner = getattr(self.s, 'call_owner', None)
            if owner:
                await owner.release('music', self._lease_generation)

    def stream_ended(self, chat_id):
        from .behanc_consolidated.music import note_eof
        if note_eof(self, chat_id):
            return
        """Somente EOF nativo fora da janela de substituicao autoriza replay.

        Alertas PCM em PRoot nao devem causar reinicio por si so: o /proc
        pode reportar o processo antigo ou um contador de escrita estagnado.
        """
        if chat_id != self.chat_id or self.current is None or self.state != 'playing':
            return
        if self._request_skip or not self._audio_file:
            return
        now = time.monotonic()
        if self.current.duration <= 0:
            # Neither the page nor the file said how long it is: this is the end.
            self._request_skip = True
            return
        if now - self._started < 12:
            LOG.info('MG51 AUDIO | stale_native_eof_ignored | age=%.1fs', now-self._started)
            return
        remaining = self._play_duration(self.current) - self._elapsed()
        if remaining <= 9:
            LOG.info('MG51 AUDIO | natural_end | remaining=%.1fs', remaining)
            self._request_skip = True
            return
        if self._audio_recover_attempts >= self._audio_recover_limit:
            LOG.warning('MG51 AUDIO | early_eof_after_repair | remaining=%.1fs | next', remaining)
            # Never sit in silence: a source that died twice moves to the next track.
            self._request_skip = True
            return
        if self._audio_resume_pending or now-self._mg51_last_recovery_at < 45:
            return
        self._audio_resume_pending = True
        self._mg51_recover_reason = 'native_audio_eof'
        self._audio_recover_after = max(self._audio_recover_after, now + 2)
        LOG.warning('MG51 AUDIO | native_eof_confirmed | remaining=%.1fs | resume_at=%.1fs',
                    remaining, self._elapsed())

    async def _recover_audio(self, track):
        # BEHANC_CONSOLIDATED_1_MUSIC
        from .behanc_consolidated.music import recover_music
        return await recover_music(self, track)


    async def _download_next_media(self, track, folder):
        """Download only, without entering or changing the Telegram call."""
        native = getattr(self.media, 'download_voice', None)
        if native is not None:
            try:
                return await native(track, folder)
            except (MusicError, ValueError) as exc:
                if isinstance(exc, MusicProviderError) and not exc.fallback_allowed:
                    raise
                LOG.info('MUSIC PREFETCH | native_unavailable=%s', type(exc).__name__)
        return await self.media.download(track, folder)

    def _prefetch_candidate(self):
        if not self.queue:
            return None
        presence = getattr(self.s, 'music_presence', None)
        try:
            index = presence.next_index(self.queue) if presence else 0
        except (AttributeError, IndexError, TypeError, ValueError):
            return None
        if index is None or not isinstance(index, int) or not 0 <= index < len(self.queue):
            return None
        return self.queue[index]

    async def _prime_next(self, track, folder):
        try:
            from .music_media import BACKGROUND
            BACKGROUND.set(True)  # this task only: a song is playing right now
            file = Path(await self._download_next_media(track, folder))
            if not file.is_file() or file.stat().st_size <= 0:
                raise MusicError('prefetched media file is empty or missing')
            LOG.info('MUSIC PREFETCH | ready | bytes=%d', file.stat().st_size)
            return file
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # If the early transfer failed, normal preparation may retry once
            # after this item becomes current, with the original error handler.
            LOG.warning('MUSIC PREFETCH | failure=%s', type(exc).__name__)
            return None

    async def _discard_prefetch(self):
        task, folder = self._next_prefetch_task, self._next_prefetch_folder
        self._next_prefetch_task = self._next_prefetch_track = self._next_prefetch_folder = None
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if folder is not None:
            await asyncio.to_thread(shutil.rmtree, folder, True)

    async def _maybe_prefetch(self):
        """One low-priority future download; active native source is not touched."""
        if self.state != 'playing' or self.current is None:
            return
        track = self._prefetch_candidate()
        if track is None:
            if self._next_prefetch_task is not None and not self.queue:
                await self._discard_prefetch()
            return
        if self._next_prefetch_track is track and self._next_prefetch_task is not None:
            return
        if self._next_prefetch_task is not None:
            await self._discard_prefetch()
        folder = Path(tempfile.mkdtemp(prefix='music_next_', dir=str(self.s.config.data_dir)))
        self._next_prefetch_track = track
        self._next_prefetch_folder = folder
        self._next_prefetch_task = asyncio.create_task(
            self._prime_next(track, folder), name='music_next_prefetch')
        LOG.info('MUSIC PREFETCH | started | queue_length=%d', len(self.queue))

    async def _consume_prefetch(self, track):
        """Pass ownership of a prepared file/folder to the current track."""
        if self._next_prefetch_track is not track or self._next_prefetch_task is None:
            return None
        task, folder = self._next_prefetch_task, self._next_prefetch_folder
        self._next_prefetch_task = self._next_prefetch_track = self._next_prefetch_folder = None
        try:
            # Already under way with its own deadline: finishing it is always
            # sooner than starting the same download again.
            file = await task
            if file is not None and file.is_file() and file.stat().st_size > 0:
                return folder, file
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.to_thread(shutil.rmtree, folder, True)
            raise
        except Exception as exc:
            LOG.warning('MUSIC PREFETCH | consume_failed=%s', type(exc).__name__)
        await asyncio.to_thread(shutil.rmtree, folder, True)
        return None

    async def _unmute_current(self):
        try:
            driver = getattr(self.s.voice, 'driver', None)
            if (self.current is not None and self.state == 'playing'
                    and self.s.voice.connected and driver and driver.connected
                    and not self._request_skip and not self._audio_resume_pending):
                result = await asyncio.wait_for(driver.ensure_audio(self.chat_id), timeout=8)
                LOG.debug('MUSIC AUDIO | reassert_native_unmute=%s', bool(result))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Observational/repair RPC must not break the queue task.
            LOG.info('MUSIC AUDIO | reassert_unavailable=%s', type(exc).__name__)

    def _schedule_unmute(self):
        if (self.state != 'playing' or self.current is None or self._voice_missing_since
                or self._request_skip or self._audio_resume_pending):
            return
        now = time.monotonic()
        if now - self._last_unmute_attempt < 45:
            return
        driver = getattr(self.s.voice, 'driver', None)
        if not (self.s.voice.connected and driver and driver.connected):
            return
        if self._unmute_task is not None and not self._unmute_task.done():
            return
        self._last_unmute_attempt = now
        self._unmute_task = asyncio.create_task(self._unmute_current(), name='music_unmute_maintenance')

    async def _restore_mode(self):
        if self._previous_mode is None:
            return
        old = self._previous_mode
        self._previous_mode = None
        try:
            await self.s.voice.set_mode(self.chat_id, 'join' if old == 'manual' else old)
            if old == 'auto':
                # Restart the duty cycle after music playback to avoid immediate forced rest.
                self.s.voice.joined_at = self.s.voice.clock()
        except Exception:
            LOG.exception('Unable to restore voice mode after music')

    async def _cleanup(self):
        from .behanc_consolidated.music import cleanup_music
        return await cleanup_music(self)

    async def _finish(self):
        self._mg115_audio.reset()
        await self._cleanup()
        # MG40_UNIFIED_AV: When a mix/playlist has a next item, replace
        # the existing native source directly. A silence() between each
        # track creates an additional call-source switch and can cause
        # mute/unmute events and stale StreamEnded callbacks.
        # STOP and last-item end still restore listener silence normally.
        if not self.queue and self.s.voice.connected and self.s.voice.driver:
            try:
                await self.s.voice.driver.silence(self.chat_id)
                from .behanc_consolidated.music import drain_music_files
                await drain_music_files(self)
            except Exception as exc:
                await self.s.errors.record('music_silence', exc, self.chat_id)
        self.current = None
        self.state = 'idle'
        self._audio_file = None
        self._audio_resume_pending = False
        self._mg70_audio_guard.reset()  # MG70_MUSIC_COMPAT
        self._audio_recover_attempts = 0
        self._audio_recover_after = 0.0
        self._mg51_last_recovery_at = 0.0
        self._mg51_recover_reason = ''
        self._mg48_pcm_watch.reset()
        self._request_skip = False
        self._played = self._started = self._pause_at = 0.0
        if not self.queue:
            await self._restore_mode()
            owner = getattr(self.s, 'call_owner', None)
            if owner:
                await owner.release('music', self._lease_generation)

    async def _announce(self, track, large):
        text = (f'<b>Music · Now playing</b>\n\n'
                f'<b>{escaped(str(track.title or "")[:300])}</b>\n'
                f'{escaped(str(track.artist or "")[:200])}\n'
                f'Duration: {duration_label(self._play_duration(track))}\n'
                f'Source: {escaped(track.source)}')
        try:
            if large and large.exists():
                from .profile_brand_v616 import load_brand
                from .photo_brand_v617 import branded_photo
                import io
                data = await asyncio.to_thread(large.read_bytes)
                logo = await asyncio.to_thread(load_brand, self.s.config.data_dir, self.chat_id)
                if logo:
                    data = await asyncio.to_thread(branded_photo, data, logo)
                await self.s.bot.send_photo(self.chat_id, io.BytesIO(data), caption=text, parse_mode='HTML',
                                            read_timeout=35, write_timeout=35)
            else:
                await self.s.bot.send_message(self.chat_id, text, parse_mode='HTML')
        except Exception as exc:
            await self.s.errors.record('music_notice', exc, self.chat_id)

    async def _prepare_current(self, track):
        # Prefer the queued download. If it failed/not ready, normal download is the fallback.
        prepared = await self._consume_prefetch(track)
        folder, preloaded = prepared if prepared else (
            Path(tempfile.mkdtemp(prefix='music_', dir=str(self.s.config.data_dir))), None)
        self._folder = folder
        _mg48_join_task = None  # BEHANC_OPTIMIZER_62948
        try:
            # Join the call concurrently with the download. This removes
            # sequential join latency without changing playback quality.
            if self._previous_mode is None:
                old, _ = await self.s.voice._desired()
                self._previous_mode = old
                _mg48_join_task = asyncio.create_task(
                    self.s.voice.set_mode(self.chat_id, 'join'), name='music_join_62948')
            # Prefer native bestaudio (no lossy MP3 roundtrip). If a provider
            # yields an unsupported container, retain the original MP3 path.
            file = preloaded if preloaded is not None else await self._download_next_media(track, folder)
            if preloaded is not None:
                LOG.info('MUSIC PREFETCH | cache_hit=1 | title_not_logged=1')
            if self._request_skip or self.current is not track:
                return
            if _mg48_join_task is not None:
                # Join and download run concurrently; one bounded join attempt.
                await asyncio.wait_for(_mg48_join_task, timeout=32)
            begin = time.monotonic()
            while not self.s.voice.connected:
                if self._request_skip or self.current is not track:
                    return
                waited = time.monotonic() - begin
                # A worker that is still booting (slow under PRoot) gets up to 180 s.
                diag = getattr(self.s.voice.driver, 'diagnostics', lambda: {})() or {}
                booting = diag.get('alive') and not diag.get('permanent_error')
                if waited >= (180 if booting else 32):
                    raise MusicError("couldn't join the call\n\ncheck /call status")
                await asyncio.sleep(.15)
            if self._request_skip or self.current is not track:
                return
            try:
                self.s.voice.driver.bind_stream_end(self.stream_ended)
            except (AttributeError, ImportError):
                LOG.info('Stream-end event unavailable; using duration clock.')
            from .behanc_consolidated.music import play_music_track, drain_music_files
            if not await play_music_track(self, track, file):
                return
            if self._request_skip or self.current is not track:
                return
            await drain_music_files(self)
            if self._request_skip or self.current is not track:
                return
            self._behanc_resume_offset = 0.0
            LOG.info('MG50 AUDIO | music_started | backend=ffmpeg_direct_v40')
            self._audio_file = Path(file)
            self._audio_recover_attempts = 0
            self._audio_resume_pending = False
            self._mg51_last_recovery_at = 0.0
            self._mg51_recover_reason = ''
            self._audio_recover_after = time.monotonic() + 12
            self._mg48_pcm_watch.reset()
            self._played = 0
            self._started = time.monotonic()
            self._last_unmute_attempt = self._started
            self._pause_at = 0
            if self._request_skip or self.current is not track:
                return
            self.state = 'playing'
            self._mg70_audio_guard.reset()  # MG70_MUSIC_COMPAT
            task=asyncio.create_task(self._telegraph.announce(track),name='music_telegraph_announcement')
            self._announcements.add(task)
            task.add_done_callback(self._announcements.discard)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._request_skip or self.current is not track:
                LOG.info('MG473 stale preparation exception ignored kind=%s',type(exc).__name__)
                return
            self.last_error = type(exc).__name__ + ': ' + str(exc)[:180]
            self.state = 'error'
            reason = 'try another source or track'
            if isinstance(exc, MusicProviderError):
                reason = str(exc).partition('] ')[2] or reason
            if getattr(exc, 'code', '') not in ('TOO_LONG', 'TOO_LARGE'):
                await self.s.errors.record('music_playback', exc, self.chat_id)
            try:
                await self.s.bot.send_message(self.chat_id,
                    f'skipped {escaped(track.title)}\n\n{escaped(reason)}', parse_mode='HTML')
            except Exception:
                pass
            self._request_skip = True
        finally:
            if _mg48_join_task is not None and not _mg48_join_task.done():
                _mg48_join_task.cancel()
                try:
                    await asyncio.wait_for(_mg48_join_task, timeout=3)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass

    async def run(self):
        from .behanc_consolidated.music import connection_lost, connection_needs_restart
        await self.load()
        self.s.config.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            while True:
                # MG_AUDIO_RECOVERY_62730: avoid replacing audio with silence on transient disconnects.
                # MG115_AUDIO_WATCH: passive decoder telemetry inside audio recovery loop.
                self._mg115_audio.inspect(self)
                if self.current and self.state in ('playing', 'paused') and not self.s.voice.connected:
                    if not self._voice_missing_since:
                        connection_lost(self)
                        self._voice_missing_since = time.monotonic()
                        LOG.warning('MG30 AUDIO | call_connection_lost | preserving_track=1')
                    elif time.monotonic() - self._voice_missing_since >= self._voice_grace_seconds:
                        self.last_error = 'Call engine disconnected beyond recovery window.'
                        LOG.warning('MG30 AUDIO | call_lost_timeout | grace=%ss', self._voice_grace_seconds)
                        self._request_skip = True
                elif self._voice_missing_since and self.current and self.state == 'paused':
                    pass  # back in the call, still paused: /resume restarts the song where it was
                else:
                    if self._voice_missing_since and self.current and self.state == 'playing':
                        gap = time.monotonic() - self._voice_missing_since
                        if connection_needs_restart(self, gap):
                            self._audio_recover_attempts = 0  # the one-replay limit is for broken files
                            self._audio_resume_pending = True
                            self._mg51_recover_reason = 'confirmed_connection_outage'
                            self._audio_recover_after = max(self._audio_recover_after,
                                                            time.monotonic() + 3)
                            LOG.warning('MG51 AUDIO | genuine_reconnect | gap=%.1fs | resume=pending', gap)
                        elif gap > 0:
                            LOG.info('MG51 AUDIO | transient_connection_event | gap=%.1fs | replay=0', gap)
                    self._voice_missing_since = 0.0
                # MG48: inspect native PCM output telemetry. In PRoot, /proc
                # may hide processes, so a missing sample is NOT proof of silence.
                if (self.current and self.state == 'playing' and self._audio_file
                        and self.s.voice.connected and self.s.voice.driver
                        and not self._request_skip and not self._audio_resume_pending
                        and self._audio_recover_attempts < self._audio_recover_limit):
                    _mg49_info = getattr(self.s.voice.driver, 'telemetry', None) or {}
                    _mg49_backend = (_mg49_info.get('stream') or {}).get('audio_backend', '')
                    # MG50: FFmpeg direto possui subprocesso observavel.
                    # Na ausencia de /proc suportado nao inventar silencios.
                    _mg48_reason = self._mg48_pcm_watch.check(
                        _mg49_info,
                        remaining=self._play_duration(self.current)-self._elapsed(),
                        now=time.monotonic())
                    if _mg48_reason:
                        # MG51: o observador /proc nao mede o som ouvido na call.
                        # Um falso positivo nao pode reiniciar uma musica em andamento.
                        now = time.monotonic()
                        if now-self._mg51_telemetry_notice_at >= 35:
                            self._mg51_telemetry_notice_at = now
                            LOG.warning('MG51 AUDIO | pcm_observation=%s | replay=0 | '
                                        'awaiting_native_eof=1', _mg48_reason)
                        self._mg48_pcm_watch.reset()
                # MG70_MUSIC_COMPAT: observe verified audio loss; no session restart.
                if (self.current and self.state == 'playing' and not self._request_skip
                        and not self._audio_resume_pending
                        and self.s.voice.connected
                        and self._audio_recover_attempts < self._audio_recover_limit):
                    _mg70_driver = getattr(self.s.voice, 'driver', None)
                    if (_mg70_driver and getattr(_mg70_driver, '_media_kind', '') == 'play_audio'):
                        try:
                            _mg70_remaining = self._play_duration(self.current) - self._elapsed()
                            _mg70_reason = self._mg70_audio_guard.check(
                                getattr(_mg70_driver, 'telemetry', None),
                                remaining=_mg70_remaining, playing=True)
                            if _mg70_reason:
                                LOG.warning('MG70 AUDIO | confirmed_%s | bounded_replay', _mg70_reason)
                                self._audio_resume_pending = True
                                self._mg70_audio_guard.reset()
                        except (AttributeError, TypeError, ValueError) as _mg70_exc:
                            LOG.debug('MG70 AUDIO | observation_unavailable | %s', type(_mg70_exc).__name__)
                # MG34: passive PCM observation; native RPC only in existing recovery.
                from .music_queue_continuity_v62834 import observe as _observe_pcm34
                _observe_pcm34(self)
                if (self.current and self.state == 'playing' and self._audio_resume_pending
                        and not self._request_skip and time.monotonic() >= self._audio_recover_after
                        and not (self._audio_recover_task and not self._audio_recover_task.done())
                        and self.s.voice.connected and self.s.voice.driver
                        and self.s.voice.driver.connected):
                    self._audio_resume_pending = False
                    self._audio_recover_task = asyncio.create_task(
                        self._recover_audio(self.current), name='mg30_audio_recovery')
                if self._request_skip and self.current:
                    await self._finish()
                if (self.current and self.state == 'playing' and not self._voice_missing_since
                        and self._elapsed() >= self._play_duration(self.current)):
                    await self._finish()
                if not self.current and self.queue:
                    budget = getattr(self.s.voice.driver, 'budget', None)
                    if budget and budget.wait:
                        await asyncio.sleep(.5)
                        continue
                    # MG20_CHESS_MUSIC_62820: present requester first, no silent queue loss.
                    presence = getattr(self.s, 'music_presence', None)
                    candidate = presence.next_index(self.queue) if presence else 0
                    if candidate is None:
                        await asyncio.sleep(.6)
                        continue
                    self.queue.rotate(-candidate)
                    self.current = self.queue.popleft()
                    self.queue.rotate(candidate)
                    self.state = 'loading'
                    self._prepare = asyncio.create_task(self._prepare_current(self.current), name='music_prepare')
                if self.current and self.state == 'playing':
                    await self._maybe_prefetch()
                    self._schedule_unmute()
                elif not self.queue and self._next_prefetch_task is not None:
                    await self._discard_prefetch()
                await _behanc64_wait(self, .12 if self.queue or (self.current and self.state == 'loading') else .3)
        finally:
            self.queue.clear()
            await self._discard_prefetch()
            if self._unmute_task is not None and not self._unmute_task.done():
                self._unmute_task.cancel()
                await asyncio.gather(self._unmute_task, return_exceptions=True)
            await self._cleanup()
            if self.s.voice.connected and self.s.voice.driver:
                try: await self.s.voice.driver.silence(self.chat_id)
                except Exception: pass
            await self._restore_mode()
            self.current = None
            self.state = 'idle'
            owner = getattr(self.s, 'call_owner', None)
            if owner:
                await owner.release('music', self._lease_generation)

    async def send_audio(self, query, user_id, chat_id, *, progress=None):
        from .music_clean_v6256 import send_clean_music
        return await send_clean_music(self, query, user_id, chat_id, progress=progress)


# BEHANC_MUSIC_REP_62864_1
from .behanc_v62864.music import wait_tick as _behanc64_wait
Music._behanc64_fast_cleanup = False
Music._behanc64_cleanup_ast = '826cd1909f893586d4dd73e2cd7e1998f1471f2fae60ba40ea86b04d5e9e97d6'
