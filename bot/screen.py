"""Broadcast downloaded public media through the configured MTProto group call.

Status edits report Telegram Bot API request latency, not WebRTC or call RTT.
PyTgCalls currently provides no reliable per-call ping / packet loss value here.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

from .link_media import LinkMediaError, ProgressNotice, time_label, media_failure, MediaResult
from .call_media import probe_media
from .screen_media import render_photo_clip, photo_duration
from .workload import media_slot
from .screen_protocol_v6274 import iter_screen_sources  # MG6274_SCREEN_CONSUMER

_SOURCE_FAILURES = frozenset({
    'LinkMediaError', 'DownloadError', 'ExtractorError', 'UnsupportedError', 'GeoRestrictedError',
    'HTTPStatusError', 'ConnectError', 'ConnectTimeout', 'ReadTimeout', 'PoolTimeout',
    'RemoteProtocolError', 'TimeoutError', 'MegaError'})


def _expected_source_failure(exc) -> bool:
    return any(k.__name__ in _SOURCE_FAILURES for k in type(exc).__mro__)
from .screen_stability_v6273 import iter_items
from .screen_stream_compat_v6272 import normalize_sources
# Preserve the previously installed video-flow regeneration. Some complete
# MediaGuard archives omit the older guard module; in that case apply a
# conservative telemetry-only fallback rather than prevent the bot from loading.
from .stream_metrics_v600 import LatencyWindow, VideoTrackWatchdog
try:
    from .video_health_v579 import VideoFlowGuard
except ImportError:
    class VideoFlowGuard:
        def __init__(self, start=None):
            self._start = start if start is not None else time.monotonic()
            self._watch = VideoTrackWatchdog()

        def check(self, resources, *, paused=False, remaining=None):
            if remaining is not None and remaining < 15:
                return None
            now = time.monotonic()
            observed = self._watch.observe(resources, now, playing=not paused,
                                           elapsed=now - self._start)
            return 'audio_without_video_confirmed' if observed else None

LOG = logging.getLogger('media_guard.screen')
PROFILES = ('auto', 'quality', 'balanced', 'stable')
# On a tablet the call encodes video in software. 720p at 30 fps saturates the
# CPU and the stream stutters for everyone; 480p plays smoothly. "auto" now
# means balanced unless SCREEN_AUTO_PROFILE asks for more.
AUTO_PROFILE = os.getenv('SCREEN_AUTO_PROFILE', 'balanced').strip().lower()
if AUTO_PROFILE not in ('quality', 'balanced', 'stable'):
    AUTO_PROFILE = 'balanced'
PROFILE_RESOLUTION = {'auto': {'quality': 'up to 720p', 'balanced': 'up to 480p', 'stable': 'up to 360p'}[AUTO_PROFILE], 'quality': 'up to 720p',
                      'balanced': 'up to 480p', 'stable': 'up to 360p'}
HEARTBEAT_SECONDS = 45.0
PING_SECONDS = 300.0


class Screen:
    def __init__(self, service):
        self.s = service
        self._task = None
        self._start_lock = asyncio.Lock()
        self._pending_upload_dir = None
        self._notice = None
        self._state = 'idle'
        self._title = ''
        self._started = 0.0
        self._previous_mode = None
        self._folder = None
        self._play_started = False
        self._duration = None
        self._rtt_ms = None
        self._latency = LatencyWindow()
        self._last_ping = 0.0
        self._profile = os.getenv('SCREEN_OPTIMIZATION', 'auto').strip().lower()
        if self._profile not in PROFILES:
            self._profile = 'auto'
        self._active_profile = self._profile
        self._play_profile = ''
        self._playlist_index = 0
        self._playlist_total = 0
        self._playlist_skipped = 0
        self._last_skip_reason = ''
        self._end_epoch = 0
        self._current_file = None
        self._current_kind = ''
        self._offset = 0.0
        self._seek_pending = None
        self._next_requested = False
        self._control_event = asyncio.Event()
        self._paused = False
        self._paused_since = 0.0
        self._item_limit = 0.0
        self._playlist_deadline = 0.0
        self._photo_seconds = photo_duration()
        self._photo_only = False
        self._last_heartbeat = 0.0
        self._allow_fallback = os.getenv('SCREEN_ALLOW_QUALITY_FALLBACK', '0') == '1'
        self._lease_generation = None
        self._fast_mode = False
        self._current_progressive = None
        self._mega_selection = None
        self._video_guard = None
        self._recoveries = 0
        self._last_video_alarm = ''
        # MG51: nao repetir midia por oscilacoes de /proc ou eventos atrasados.
        self._recovery_limit = max(0, min(1, int(os.getenv('MG51_SCREEN_REPAIR_LIMIT', '1'))))
        self._mg51_audio_notice_at = 0.0
        self._mg51_video_notice_at = 0.0
        self._mg51_native_recovery_at = 0.0
        from .screen_dashboard_v698 import ScreenDashboard
        self.dashboard = ScreenDashboard(service)

    @property
    def busy(self):
        return self._task is not None and not self._task.done()

    def set_optimization(self, profile):
        profile = (profile or '').strip().lower()
        profile = {'on': 'auto', 'off': 'quality', 'high': 'quality',
                   'low': 'stable', 'medium': 'balanced'}.get(profile, profile)
        if profile not in PROFILES:
            raise ValueError('Use /screen optimize auto|quality|balanced|stable.')
        self._profile = profile
        return (f'Screen · profile saved\n'
                f'Next stream: {profile.capitalize()} ({PROFILE_RESOLUTION[profile]})\n'
                'The current broadcast will not be interrupted.')

    def profile_status(self):
        current = self._play_profile.capitalize() if self._play_profile else 'None'
        return (f'Screen · settings\n'
                f'Next: {self._profile.capitalize()} ({PROFILE_RESOLUTION[self._profile]})\n'
                f'Active: {current}\n'
                'Change: /screen optimize auto|quality|balanced|stable')

    def status(self):
        if self._state == 'idle':
            return f'Screen · idle\nProfile: {self._profile.capitalize()}\nNo broadcast is active.'
        if self._state == 'live':
            return self._live_text()
        elapsed = f' · {time_label(time.monotonic() - self._started)}' if self._started else ''
        return (f'Screen · {self._state.lower()}{elapsed}\n'
                f'{self._title[:140]}\nProfile: {self._active_profile.capitalize()}')

    def position(self):
        if not self._started:
            return 0.0
        elapsed = (self._paused_since if self._paused else time.monotonic()) - self._started
        return max(0.0, self._offset + elapsed)

    def _require_live(self):
        if self._state != 'live' or self._current_file is None or not self.busy:
            raise LinkMediaError('No video or photo is currently live in the call.')

    def move(self, seconds, *, absolute=False):
        """Queue a seek. The broadcast task alone controls the native stream."""
        self._require_live()
        if self._current_progressive is not None:
            raise LinkMediaError('Seek is unavailable during progressive playback. Use the standard /screen command.')
        if self._paused:
            raise LinkMediaError('Resume the screen before seeking.')
        value = float(seconds)
        if not 0 <= abs(value) <= 86400:
            raise LinkMediaError('Invalid seek amount.')
        duration = min(self._duration or self._item_limit, self._item_limit or float('inf'))
        if not duration or duration < 2:
            raise LinkMediaError('The source duration is not available for seeking.')
        target = value if absolute else self.position() + value
        target = max(0.0, min(target, duration - 1))
        self._seek_pending = target
        self._control_event.set()
        return f'SCREEN | SEEK REQUESTED\nPosition: {time_label(target)} / {time_label(duration)}'

    def next_item(self):
        self._require_live()
        self._next_requested = True
        self._control_event.set()
        return 'SCREEN | NEXT ITEM REQUESTED'

    async def pause(self):
        self._require_live()
        if self._paused:
            return 'SCREEN | ALREADY PAUSED'
        await self.s.voice.driver.pause(self.s.voice.cfg.chat_id)
        self._paused_since = time.monotonic()
        self._paused = True
        self._control_event.set()
        return 'SCREEN | PAUSED'

    async def resume(self):
        self._require_live()
        if not self._paused:
            return 'SCREEN | ALREADY PLAYING'
        await self.s.voice.driver.resume(self.s.voice.cfg.chat_id)
        self._started += time.monotonic() - self._paused_since
        self._paused = False
        self._paused_since = 0.0
        # No throughput is expected while paused. Re-arm the watchdog to
        # avoid mistaking the elapsed pause interval for a video stall.
        self._video_guard = VideoFlowGuard()
        self._control_event.set()
        return 'SCREEN | RESUMED'

    async def start(self, link, message, *, photo_seconds=None, photo_only=False, fast=False, mega_selection=None):
        async with self._start_lock:
            return await self._start_locked(link, message, photo_seconds=photo_seconds,
                                            photo_only=photo_only, fast=fast,
                                            mega_selection=mega_selection)

    async def _start_locked(self, link, message, *, photo_seconds=None, photo_only=False, fast=False, mega_selection=None):
        if self.busy:
            raise LinkMediaError('A screen stream is already active. Use /screen stop first.')
        if not self.s.voice.cfg.ready:
            raise LinkMediaError('The MTProto voice session is not configured.')
        if self.s.music.current or self.s.music.queue:
            raise LinkMediaError('Stop the music and clear its queue with /stop before starting a video stream.')
        owner = getattr(self.s, 'call_owner', None)
        self._state = 'preparing'
        self._title = 'Resolving link'
        self._started = 0.0
        self._duration = None
        self._rtt_ms = None
        self._latency = LatencyWindow()
        self._last_ping = 0.0
        self._active_profile = self._profile
        self._play_profile = ''
        self._play_started = False
        self._photo_seconds = photo_duration(photo_seconds)
        self._photo_only = bool(photo_only)
        self._fast_mode = bool(fast)
        # The MEGA browser is the only producer of a selected folder scope.
        # Validate the shape before starting an asynchronous stream task.
        if mega_selection is not None:
            from .mega_media import is_mega_folder_url
            if not isinstance(mega_selection, dict) or not isinstance(link, str) or not is_mega_folder_url(link):
                raise LinkMediaError('Folder selection is supported only for MEGA folder links.')
            has_file = isinstance(mega_selection.get('file_id'), str)
            has_folder = isinstance(mega_selection.get('folder_id'), str)
            if has_file == has_folder or (has_folder and not isinstance(mega_selection.get('recursive'), bool)):
                raise LinkMediaError('Invalid MEGA playback selection.')
        self._mega_selection = dict(mega_selection) if mega_selection is not None else None
        self._current_progressive = None
        self._video_guard = None
        self._recoveries = 0
        self._last_video_alarm = ''
        self._last_cpu_warning = 0.0
        self._current_file = None
        self._offset = 0.0
        self._seek_pending = None
        self._next_requested = False
        self._paused = False
        self._paused_since = 0.0
        self._control_event.clear()
        self._playlist_index = 0
        self._playlist_total = 0
        self._playlist_skipped = 0
        self._last_skip_reason = ''
        self._native_stream_dirty = False  # MG40: silence once at final exit only
        if owner:
            self._lease_generation = await owner.claim('screen')
        try:
            self._notice = await self.dashboard.wrap_notice(message, self)
        except BaseException:
            self._state = 'idle'
            if owner:
                await owner.release('screen', self._lease_generation)
            raise
        self._task = asyncio.create_task(self._run(link), name='screen_broadcast')
        self.dashboard.start(self)

    async def start_uploaded(self, path: Path, message):
        """Queue one verified, single-use MP4 from the private Telegram inbox."""
        from .private_upload import valid_upload_file
        if not valid_upload_file(Path(path), self.s.config.data_dir):
            raise LinkMediaError('Invalid uploaded MP4 path.')
        await self.start(Path(path), message)
        self._pending_upload_dir = Path(path).parent

    @staticmethod
    async def _validate_av(path):
        """Require a valid video stream; silent clips receive generated PCM silence."""
        try:
            probe = await probe_media(path)
            stream_types = {s.get('codec_type') for s in probe.get('streams', [])}
            if 'video' not in stream_types:
                raise LinkMediaError('File contains no playable video stream.')
            try:
                duration = float(probe.get('format', {}).get('duration') or 0)
            except (ValueError, TypeError):
                duration = 0
            return duration if 0 < duration < 100000 else None
        except FileNotFoundError as exc:
            raise LinkMediaError('Install FFmpeg and FFprobe to broadcast video.') from exc
        except asyncio.TimeoutError as exc:
            raise LinkMediaError('FFprobe exceeded its time limit.') from exc

    def _live_text(self, elapsed=None):
        elapsed = self.position() if elapsed is None else max(0.0, elapsed)
        duration = self._duration
        progress = ''
        if duration and duration > 0:
            ratio = min(1, elapsed / duration)
            filled = round(ratio * 12)
            progress = (f'\nProgress: [{"#" * filled}{"-" * (12 - filled)}] {ratio * 100:.0f}%'
                        f'\nRemaining: {time_label(max(0, duration - elapsed))}')
        samples = self._latency.report()
        last_api = samples['last'] if samples['last'] is not None else self._rtt_ms
        rtt = f'{last_api:.0f} ms' if last_api is not None else 'unavailable'
        api_stats = (f"p50={samples['median']} ms | p95={samples['p95']} ms | "
                     f"variation={samples['jitter']} ms | n={samples['samples']} | errors={samples['failed']}")
        connected = 'YES' if self.s.voice.connected else 'NO'
        driver = getattr(self.s.voice, 'driver', None)
        resources = getattr(driver, 'telemetry', {})
        cpu = resources.get('cpu_percent_one_core')
        cpu_text = f'{cpu:.1f}%' if isinstance(cpu, (float, int)) else 'unavailable'
        stream_stats = resources.get('stream') or {}
        actual = stream_stats.get('dimensions')
        actual_text = f'{actual[0]}x{actual[1]} at {actual[2]} fps' if actual else 'awaiting engine measurement'
        device = stream_stats.get('video_device', 'unconfirmed')
        preflight = 'enabled (not independently verified)' if stream_stats.get('ffmpeg_video_preflight') else 'unverified'
        decoder_processes = resources.get('ffmpeg_processes')
        ffmpeg_text = (str(decoder_processes) + ' detected'
                       if isinstance(decoder_processes, int) and decoder_processes > 0
                       else 'not observed (process detection may be incomplete)')
        ffmpeg_video = resources.get('ffmpeg_video_observed')
        ffmpeg_video_text = ('YES' if ffmpeg_video is True else
                             'NO (audio detected)' if ffmpeg_video is False
                             and resources.get('ffmpeg_audio_observed') is True
                             and isinstance(decoder_processes, int) and decoder_processes > 0 else
                             'UNKNOWN (track telemetry not conclusive)')
        video_output = resources.get('ffmpeg_video_output_bytes')
        video_flow = ('bytes observed locally' if isinstance(video_output, int) and video_output > 0 else
                      'local output not measured')
        recoveries = f'{self._recoveries}/{self._recovery_limit}'
        return (f'SCREEN | {"PAUSED" if self._paused else "LIVE"} | {"PHOTO" if self._current_kind == "photo" else "VIDEO"}\n'
                f'{self._title[:170]}\n'
                f'Playlist: {self._playlist_index}/{self._playlist_total or "?"}\n'
                f'Playback: {time_label(elapsed)} / {time_label(duration)}{progress}\n'
                f'Call connected: {connected} (session state only)\n'
                f'Quality: {self._play_profile.upper()} ({PROFILE_RESOLUTION.get(self._play_profile, "auto")})\n'
                f'Optimization: {self._active_profile.upper()}\n'
                f'Configured output: {actual_text} (not measured viewer FPS)\n'
                f'Video track: {device} | FFmpeg preflight: {preflight}\n'
                f'FFmpeg processes: {ffmpeg_text} | Video decoder observed: {ffmpeg_video_text}\n'
                f'Local video pipe: {video_flow} | Regenerations: {recoveries}\n'
                f'Raw frame feed: {getattr(getattr(self, "_screen85_meter", None), "display", "not measured")}\n'
                f'CPU (100% = one core): {cpu_text}\n'
                f'Engine RAM: {resources.get("rss_mb", "unavailable")} MB\n'
                f'Ping (Telegram Bot API): {rtt}\n'
                f'Bot API statistics: {api_stats}\n'
                'WebRTC latency / remote FPS / packet loss: not measured\n' 
                f'Updated: every {int(HEARTBEAT_SECONDS)}s\n'
                'Commands: /screen forward 10 | back 10 | seek 01:30 | next | pause | resume | stop | panel')

    async def _edit_live(self):
        try:
            await self._notice.edit_text(self._live_text())
        except Exception as exc:
            # Messages may be deleted by moderators or limited by Telegram.
            # Playback must never end due to a status-update failure.
            LOG.debug('Could not update live screen dashboard: %s', type(exc).__name__)

    async def _measure_rtt(self):
        """Measure Bot API request latency; never advertise this as call ping."""
        get_me = getattr(self.s.bot, 'get_me', None)
        if get_me is None:
            return
        begin = time.perf_counter()
        try:
            await asyncio.wait_for(get_me(), timeout=4)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._rtt_ms = None
            self._latency.failure()
            LOG.debug('Bot API ping unavailable: %s', type(exc).__name__)
        else:
            self._rtt_ms = (time.perf_counter() - begin) * 1000
            self._latency.add(self._rtt_ms)

    async def _regenerate_video(self, reason):
        """Regenerate a missing video pipe without lowering output settings.

        First replay the same track at the current offset. If still broken,
        renew the native call engine once. No unbounded reconnect loops and no
        seek on a progressive source that cannot safely resume.
        """
        # MG_SCREEN_CONTINUITY_62731: a progressive URL remains valid for
        # bounded regeneration while its spool server is alive. If the source
        # finished downloading, prefer the exact same local MP4; quality and
        # video frames remain identical. Never attempt a broken source.
        replay_file = self._current_file
        if self._current_progressive is not None:
            session = self._current_progressive.session
            if session.error is not None:
                raise LinkMediaError('The progressive source failed during playback.')
            if session.finished:
                if not session.file.is_file() or not session.file.stat().st_size:
                    raise LinkMediaError('The downloaded progressive source is missing.')
                replay_file = session.file
        if self._recoveries >= self._recovery_limit:
            raise LinkMediaError('Video track did not recover after bounded regeneration attempts.')
        # MG51: nao reiniciar um stream progressivo ainda incompleto num
        # offset que o servidor HTTP local nao garante conseguir buscar.
        if (self._current_progressive is not None and
                not self._current_progressive.session.finished):
            LOG.warning('MG51 SCREEN | progressive_recovery_deferred | '
                        'reason=%s | prevent_replay_from_zero=1', reason)
            return False
        now = time.monotonic()
        if now-self._mg51_native_recovery_at < 45:
            LOG.warning('MG51 SCREEN | recovery_rate_limited | reason=%s', reason)
            return False
        self._recoveries += 1
        self._mg51_native_recovery_at = now
        self._last_video_alarm = reason
        self._state = 'recovering'
        position = self.position()
        if self._duration:
            position = min(position, max(0.0, self._duration - 2.0))
        LOG.warning('Video generation recovery %s/%s | reason=%s | offset=%.2fs',
                    self._recoveries, self._recovery_limit, reason, position)
        driver = self.s.voice.driver
        # Escalate once: ordinary replay first, then a clean native session.
        if self._recoveries > 1 and hasattr(driver, 'recycle_video'):
            await driver.recycle_video('video_flow_regeneration')
        # A progressive loopback source is non-seekable, so FFmpeg decodes
        # forward to the requested offset. Never rewind the broadcast to zero.
        # On a fully buffered source the local file supports ordinary seeking.
        await self._play_with_profile(
            replay_file, start_seconds=position,
            bypass_audio_sidecar=reason.startswith('mg48_audio_'))
        self._current_file = replay_file
        self._offset = position
        self._started = time.monotonic()
        self._end_epoch = getattr(driver, 'stream_epoch', 0)
        self._paused = False
        self._video_guard = VideoFlowGuard(start=self._started)
        self._state = 'live'
        await self._edit_live()
        return True

    async def _monitor_live(self, playback_limit):
        """Observe the current stream; process seeks in the single owner task.

        A seek restarts FFmpeg at the new offset. It never creates a second
        overlapping download and is bounded by media duration and playlist time.
        """
        # BEHANC_SCREEN84_LIVE: bounded disk maintenance without Bot API or media deletion.
        from .screen_live_v62884 import LiveMaintenance
        if not hasattr(self, '_screen84_live_guard'):
            self._screen84_live_guard = LiveMaintenance()
        _guard84 = self._screen84_live_guard
        last_edit = time.monotonic()
        await self._edit_live()
        while True:
            _guard84.schedule_if_due(self.s.config.data_dir, self._folder, self._current_file)
            if (getattr(self, '_playlist_deadline', 0) and
                    time.monotonic() >= self._playlist_deadline):
                break
            if self._paused and time.monotonic() - self._paused_since >= 180:
                # Prevent a forgotten paused call from holding the media forever.
                await self.resume()
            if self._next_requested:
                self._next_requested = False
                break
            if self._seek_pending is not None:
                requested = self._seek_pending
                self._seek_pending = None
                await self._play_with_profile(self._current_file, start_seconds=requested)
                self._end_epoch = getattr(self.s.voice.driver, 'stream_epoch', 0)
                self._offset = requested
                self._started = time.monotonic()
                self._paused = False
                self._video_guard = VideoFlowGuard(start=self._started)
                await self._edit_live()
                last_edit = time.monotonic()
                continue
            elapsed = self.position()
            if elapsed >= playback_limit:
                break
            if self._current_progressive is not None:
                session = self._current_progressive.session
                # MG_SCREEN_STABILITY_V6259: actionable network-vs-decoder
                # diagnostics without silently lowering the requested quality.
                if hasattr(session, 'buffer_seconds') and not session.finished:
                    seconds = session.buffer_seconds(elapsed)
                    if seconds is not None and seconds < 9 and time.monotonic() - getattr(self, '_last_buffer_low_notice', 0) > 40:
                        self._last_buffer_low_notice = time.monotonic()
                        LOG.warning('SCREEN BUFFER LOW | estimated_ahead=%.1fs | downloaded=%.1fMiB | speed=%.2fMiB/s',
                                    seconds, session.size / 1048576,
                                    (getattr(session, 'download_bps', 0) or 0) / 1048576)
                if session.error is not None:
                    raise LinkMediaError('The progressive source interrupted its data transfer.')
                # MG_SCREEN_CONTINUITY_62731: stalled downloads can coexist
                # with a playable buffer. Wait for actual source errors or
                # typed StreamEnded video events before removing the picture.
                if (not session.finished and time.monotonic() - session.last_progress > 50
                        and not getattr(session, '_mg31_buffer_warning', False)):
                    session._mg31_buffer_warning = True
                    LOG.warning('MG31 SCREEN | source_buffering_slow | video_preserved=1')
            if (not self._paused
                    and getattr(getattr(self.s.voice, 'driver', None), 'stream_epoch', self._end_epoch) != self._end_epoch
                    and time.monotonic() - self._started >= 3):
                # MG_SCREEN_CONTINUITY_62731: stream-end before the video's
                # measured end is not a successful /screen completion.
                remaining = playback_limit - elapsed
                if remaining <= 8:
                    LOG.info('MG31 SCREEN | natural_video_end | remaining=%.1fs', remaining)
                    break
                LOG.warning('MG51 SCREEN | native_video_eof | remaining=%.1fs', remaining)
                if (elapsed >= 12 and self._recoveries < self._recovery_limit and
                        await self._regenerate_video('premature_video_end')):
                    last_edit = time.monotonic()
                    continue
                # Nao disparar novo replay para cada tick apos o mesmo EOF.
                self._end_epoch = getattr(self.s.voice.driver, 'stream_epoch', self._end_epoch)
            driver = getattr(self.s.voice, 'driver', None)
            # BEHANC_SCREEN85_FEED: passive rawvideo production meter, no API requests.
            if getattr(self, '_screen85_meter', None) is None:
                from .screen_frame_v62885 import FrameFeedMeter
                self._screen85_meter = FrameFeedMeter()
            _buffer85 = None
            _progressive85 = getattr(self, '_current_progressive', None)
            if _progressive85 is not None:
                _session85 = getattr(_progressive85, 'session', None)
                if _session85 is not None and hasattr(_session85, 'buffer_seconds'):
                    try:
                        _buffer85 = _session85.buffer_seconds(self.position())
                    except (ValueError, TypeError, OSError):
                        pass
            self._screen85_meter.sample(
                (getattr(driver, 'telemetry', None) or {}) if driver else {},
                paused=self._paused, progressive_buffer=_buffer85)
            # Observe contention without silently dropping resolution or FPS.
            load = (getattr(driver, 'telemetry', {}) or {}).get('cpu_percent_capacity') if driver else None
            if (isinstance(load, (int, float)) and load >= 87
                    and time.monotonic() - self._last_cpu_warning > 90):
                self._last_cpu_warning = time.monotonic()
                LOG.warning('SCREEN PERFORMANCE | process CPU capacity %.1f%%; '
                            '720p30 may be constrained by tablet CPU, decoder or PRoot', load)
            if self._video_guard and driver is not None and not self._paused:
                resources = getattr(driver, 'telemetry', None)
                reason = self._video_guard.check(resources, paused=self._paused,
                                                  remaining=playback_limit-elapsed)
                if reason:
                    # MG51: alertas da telemetria sao observacoes, nao prova de
                    # que os participantes perderam quadros no WebRTC.
                    if time.monotonic()-self._mg51_video_notice_at >= 35:
                        self._mg51_video_notice_at = time.monotonic()
                        LOG.warning('MG51 SCREEN | video_observation=%s | replay=0', reason)
            # MG34_SCREEN_SAFE_COMPAT: passive audio health, one bounded repair per item.
            # BEHANC_CONSOLIDATED_1_AUDIO_EOF: one owner of microphone recovery.
            from .behanc_consolidated.audio import recover_audio
            if await recover_audio(self, driver, remaining=playback_limit - elapsed):
                last_edit = time.monotonic()
                continue
            if not self.s.voice.connected or (hasattr(driver, 'alive') and not driver.alive):
                raise LinkMediaError('The call engine disconnected. Check /call status before retrying.')
            try:
                await asyncio.wait_for(self._control_event.wait(), timeout=max(.005, min(1.0, HEARTBEAT_SECONDS, playback_limit - elapsed)))
                self._control_event.clear()
            except asyncio.TimeoutError:
                pass
            now = time.monotonic()
            if now - self._last_ping >= PING_SECONDS:
                self._last_ping = now
                await self._measure_rtt()
            if now - last_edit >= HEARTBEAT_SECONDS:
                await self._edit_live()
                last_edit = now

    async def _play_with_profile(self, file, *, start_seconds=0, bypass_audio_sidecar=False):
        """Start or seek video; preserve the existing profile fallback policy."""
        ladder = ('quality', 'balanced', 'stable')
        if self._active_profile == 'auto':
            start = ladder.index(AUTO_PROFILE)
            choices = ladder[start:] if self._allow_fallback else (AUTO_PROFILE,)
        else:
            choices = (self._active_profile,)
        for ix, profile in enumerate(choices):
            try:
                if bypass_audio_sidecar:
                    await self.s.voice.driver.play_video(
                        self.s.voice.cfg.chat_id, file, profile,
                        start_seconds=start_seconds, bypass_audio_sidecar=True)
                elif start_seconds:
                    await self.s.voice.driver.play_video(self.s.voice.cfg.chat_id, file, profile, start_seconds=start_seconds)
                elif profile == 'quality':
                    # Compatible with legacy two-argument test drivers.
                    await self.s.voice.driver.play_video(self.s.voice.cfg.chat_id, file)
                else:
                    await self.s.voice.driver.play_video(self.s.voice.cfg.chat_id, file, profile)
                self._play_profile = profile
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                from .voice_process import WorkerUnavailable, RemoteCallError
                if isinstance(exc, WorkerUnavailable) or (isinstance(exc, RemoteCallError) and (exc.permanent or exc.retry_after)):
                    raise
                if ix == len(choices) - 1:
                    raise
                LOG.warning('Video startup failed for profile %s; retrying lower resolution', profile)
                await asyncio.sleep(.6)

    async def _run(self, link):
        try:
            async with media_slot(self.s, foreground=True):
                await self._broadcast(link)
        finally:
            await self.dashboard.stop()
            if isinstance(link, Path):
                # Also handles stop() during extraction or pending call startup.
                inbox = link.parent
                if self._pending_upload_dir == inbox:
                    self._pending_upload_dir = None
                try:
                    if inbox.name.startswith('screen_inbox_') and inbox.resolve().is_relative_to(self.s.config.data_dir.resolve()):
                        await asyncio.to_thread(shutil.rmtree, inbox, True)
                except OSError:
                    LOG.warning('Could not clear upload inbox directory')
            owner = getattr(self.s, 'call_owner', None)
            if owner:
                await owner.release('screen', self._lease_generation)
            if self._folder is None:
                self._state = 'idle'

    async def _broadcast(self, link):
        self.s.config.data_dir.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix='screen_', dir=str(self.s.config.data_dir)))
        self._folder = folder
        notice = ProgressNotice(self._notice, 'SCREEN')
        async def playlist_notice(event, force=False):
            if event.get('stage') == 'collection':
                self._playlist_total = max(self._playlist_total, int(event.get('total_items') or 0))
            if event.get('item_index') is not None:
                self._playlist_index = max(1, int(event['item_index']))
            if event.get('stage') == 'item_skipped':
                self._playlist_skipped += 1
                self._last_skip_reason = str(event.get('reason') or 'Media unavailable')[:180]
                force = True
            await notice(event, force=force)
        started_broadcast = time.monotonic()
        completed = 0
        photos_shown = 0
        failed = 0
        last_title = ''
        try:
            if self._previous_mode is None:
                old, _ = await self.s.voice._desired()
                self._previous_mode = old
                await self.s.voice.set_mode(self.s.voice.cfg.chat_id, 'join')
            extractor = getattr(self.s, 'screen_links', None) or self.s.links
            from .link_media import MediaBatch
            if isinstance(link, Path):
                from .private_upload import valid_upload_file
                from .screen_long_v62882 import valid_movie
                if valid_upload_file(link, self.s.config.data_dir):
                    # Single-use private uploads retain their previous ownership.
                    async def local_sources():
                        destination = folder / 'item_001'
                        destination.mkdir(parents=True, exist_ok=True)
                        copy = destination / 'uploaded.mp4'
                        await asyncio.to_thread(shutil.move, str(link), str(copy))
                        yield MediaResult(copy, 'video', 'Telegram MP4 upload',
                                          'telegram:private-upload', copy.stat().st_size)
                    sources = local_sources()
                elif valid_movie(link):
                    # BEHANC_SCREEN82: read-only, zero-copy source; never delete it.
                    async def local_sources():
                        yield MediaResult(link, 'video', link.stem[:120],
                                          'local:screen-library', link.stat().st_size)
                    sources = local_sources()
                else:
                    raise LinkMediaError('The local movie path is not in the approved library.')
            elif hasattr(extractor, 'screen_sources'):
                # Retain compatibility with custom download backends that do
                # not accept the optional fast parameter.
                if self._mega_selection is not None:
                    sources = extractor.screen_sources(link, folder, playlist_notice,
                                                       mega_selection=self._mega_selection)
                elif self._fast_mode and hasattr(extractor, 'screen'):
                    sources = extractor.screen_sources(link, folder, playlist_notice, fast=True)
                else:
                    sources = extractor.screen_sources(link, folder, playlist_notice)
            else:
                # Compatibility with a custom downloader supplied by older builds.
                async def legacy_sources():
                    item = await extractor.retrieve(link, folder, playlist_notice)
                    if isinstance(item, MediaBatch):
                        for candidate in item.items:
                            if candidate.kind in ('video', 'photo', 'animation'):
                                yield candidate
                    else:
                        yield item
                sources = legacy_sources()
            total_seconds = max(60, min(21600, int(os.getenv('SCREEN_PLAYLIST_MAX_SECONDS', '18000'))))
            playlist_deadline = time.monotonic() + total_seconds
            self._playlist_deadline = playlist_deadline
            last_error = None
            async for media in iter_screen_sources(sources):
                if time.monotonic() >= playlist_deadline:
                    break
                if media.kind not in ('video', 'photo', 'animation') or (
                        self._photo_only and media.kind == 'video'):
                    failed += 1
                    # Explicit photo mode skips videos without ever starting a stream.
                    item_path = Path(media.file)
                    if item_path.is_relative_to(folder):
                        if item_path.parent != folder:
                            await asyncio.to_thread(shutil.rmtree, item_path.parent, True)
                        else:
                            item_path.unlink(missing_ok=True)
                    continue
                self._playlist_index = max(self._playlist_index, completed + failed + self._playlist_skipped + 1)
                self._playlist_total = max(self._playlist_total, self._playlist_index)
                # Exclude earlier downloaded movies while preserving current file.
                self._state = 'preparing'
                self._title = media.title
                self._duration = None
                self._play_started = False
                self._started = 0.0
                self._offset = 0.0
                self._paused = False
                self._paused_since = 0.0
                self._seek_pending = None
                self._next_requested = False
                self._control_event.clear()
                self._recoveries = 0
                self._mg51_native_recovery_at = 0.0
                self._mg51_audio_notice_at = 0.0
                self._mg51_video_notice_at = 0.0
                self._video_guard = None
                self._last_video_alarm = ''
                generated = None
                try:
                    LOG.info('SCREEN TIMING | source ready after %.2fs',
                             time.monotonic() - started_broadcast)
                    progressive = bool(getattr(media, 'progressive', False))
                    self._current_progressive = media if progressive else None
                    playback_file = media.file
                    self._current_kind = 'video'
                    if media.kind in ('photo', 'animation'):
                        self._current_kind = 'photo'
                        generated = Path(media.file).parent / 'screen_still.mp4'
                        playback_file = await render_photo_clip(media.file, generated, self._photo_seconds)
                        # The raw original is no longer needed once converted.
                        Path(media.file).unlink(missing_ok=True)
                    _mg74_probe_started = time.monotonic()
                    try:
                        probed = await self._validate_av(media.probe_file if progressive else playback_file)
                    except Exception as _mg74_exc:
                        LOG.warning('MG74 SCREEN | stage=probe_media error=%s elapsed_ms=%d',
                                    type(_mg74_exc).__name__, int((time.monotonic()-_mg74_probe_started)*1000))
                        raise
                    LOG.info('MG74 SCREEN | stage=probe_media elapsed_ms=%d progressive=%s',
                             int((time.monotonic()-_mg74_probe_started)*1000), progressive)
                    try:
                        supplied = float(media.duration) if media.duration else 0
                    except (ValueError, TypeError):
                        supplied = 0
                    self._duration = (probed if self._current_kind == 'photo' else
                                      supplied if supplied > 0 else probed)
                    if progressive:
                        self._title = f'{self._title} [progressive {media.session.offer.get("height", "?")}p]'
                    self._state = 'connecting'
                    await notice({'stage': 'connecting'}, force=True)
                    deadline = time.monotonic() + min(240, max(60, int(os.getenv('SCREEN_JOIN_TIMEOUT', '180'))))
                    while not self.s.voice.connected:
                        driver = getattr(self.s.voice, 'driver', None)
                        if driver is not None and hasattr(driver, 'diagnostics'):
                            state = driver.diagnostics()
                            if state.get('permanent_error'):
                                raise LinkMediaError('MTProto authentication or voice session is unavailable. Check /callhealth.')
                            delay = state.get('retry_in') or 0
                            if delay and delay >= max(1, int(deadline - time.monotonic())):
                                raise LinkMediaError('Call engine recovery is in cooldown. Check /callhealth.')
                        if time.monotonic() >= deadline:
                            raise LinkMediaError('Voice did not join before the bounded timeout. Check /callhealth.')
                        await asyncio.sleep(.25)
                    self._current_file = playback_file
                    _mg74_native_started = time.monotonic()
                    try:
                        await self._play_with_profile(playback_file)
                    except Exception as _mg74_exc:
                        LOG.warning('MG74 SCREEN | stage=native_start error=%s elapsed_ms=%d',
                                    type(_mg74_exc).__name__, int((time.monotonic()-_mg74_native_started)*1000))
                        raise
                    LOG.info('MG74 SCREEN | stage=native_start elapsed_ms=%d',
                             int((time.monotonic()-_mg74_native_started)*1000))
                    LOG.info('SCREEN TIMING | stream initiated after %.2fs | requested_profile=%s',
                             time.monotonic()-started_broadcast, self._play_profile)
                    self._end_epoch = getattr(self.s.voice.driver, 'stream_epoch', 0)
                    self._play_started = True
                    self._native_stream_dirty = True
                    self._state = 'live'
                    self._started = time.monotonic()
                    self._offset = 0.0
                    self._video_guard = VideoFlowGuard(start=self._started)
                    self._item_limit = min(float(self._duration or extractor.max_seconds) + 1,
                                           float(extractor.max_seconds),
                                           max(1.0, playlist_deadline - self._started))
                    await self._monitor_live(self._item_limit)
                    completed += 1
                    if self._current_kind == 'photo':
                        photos_shown += 1
                    last_title = self._title
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failed += 1
                    last_error = exc
                    LOG.warning('Screen playlist item %s failed: %s: %s',
                                self._playlist_index, type(exc).__name__, media_failure(exc))
                    await self.s.errors.record('screen_item', exc, self.s.voice.cfg.chat_id)
                    driver = getattr(self.s.voice, 'driver', None)
                    if not self.s.voice.connected or (hasattr(driver, 'alive') and not driver.alive):
                        raise
                finally:
                    # Stop the source before deleting it; release open file descriptors.
                    self._current_file = None
                    self._current_progressive = None
                    self._video_guard = None
                    self._paused = False
                    self._control_event.clear()
                    # MG40: No extra mute/silence source between playlist videos.
                    # The next item replaces the prior stream in the same call.
                    # Final cleanup still restores silence exactly once.
                    self._play_started = False
                    # A live spool must close its HTTP server and writer before deletion.
                    if getattr(media, 'progressive', False):
                        await media.close()
                    else:
                        item_path = Path(media.file)
                        if item_path.parent != folder and item_path.parent.is_relative_to(folder):
                            await asyncio.to_thread(shutil.rmtree, item_path.parent, True)
                        elif item_path.is_relative_to(folder):
                            item_path.unlink(missing_ok=True)
                    if generated and generated.exists():
                        generated.unlink(missing_ok=True)
            if completed == 0:
                message = (media_failure(last_error) if last_error else
                           self._last_skip_reason or 'No compatible video was found.')
                raise LinkMediaError(f'No playable video was broadcast. '
                                     f'Skipped: {self._playlist_skipped + failed}. {message}')
            self._state = 'completed'
            try:
                await self._notice.edit_text(
                    f'SCREEN | {"PARTIAL" if failed + self._playlist_skipped else "ENDED"}\nVideos played: {completed - photos_shown}\nPhotos shown: {photos_shown}\nMedia played: {completed}\nSkipped/failed: {failed + self._playlist_skipped}\n'  # MG_SCREEN_PARTIAL_62719
                    f'Last item: {last_title[:170]}'
                    + (f'\nLast unavailable item: {self._last_skip_reason[:130]}' if self._last_skip_reason else ''))  # MG62712_FINAL_REPORT
            except Exception:
                pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._state = 'failed'
            if _expected_source_failure(exc):
                # The link itself could not be played (private, removed, blocked,
                # timeout). That is information for the user, not a bot bug.
                LOG.warning('Screen source unavailable | %s: %s', type(exc).__name__, media_failure(exc))
            else:
                LOG.exception('Screen playback failed | %s: %s', type(exc).__name__, media_failure(exc))
            await self.s.errors.record('screen_broadcast', exc, self.s.voice.cfg.chat_id)
            try:
                await self._notice.edit_text(
                    f'SCREEN | FAILED\n{media_failure(exc)[:300]}\n'
                    f'Videos played: {completed}\nSkipped/failed: {failed + self._playlist_skipped}')
            except Exception:
                pass
        finally:
            self._state = 'ending'
            if (self.s.voice.driver and getattr(self, '_native_stream_dirty', False)
                    and getattr(self.s.voice.driver, 'alive', self.s.voice.connected)):
                try:
                    await self.s.voice.driver.silence(self.s.voice.cfg.chat_id)
                except Exception:
                    LOG.exception('Could not restore listener audio after screen')
            if self._previous_mode is not None:
                mode = self._previous_mode
                self._previous_mode = None
                try:
                    await self.s.voice.set_mode(self.s.voice.cfg.chat_id, 'join' if mode == 'manual' else mode)
                    if mode == 'auto':
                        self.s.voice.joined_at = self.s.voice.clock()
                except Exception:
                    LOG.exception('Unable to restore automatic voice mode')
            await asyncio.to_thread(shutil.rmtree, folder, True)
            self._folder = None
            self._state = 'idle'
            self._title = ''
            self._started = 0.0
            self._duration = None
            self._rtt_ms = None
            self._play_started = False
            self._native_stream_dirty = False
            self._play_profile = ''
            self._current_file = None
            self._current_kind = ''
            self._offset = 0.0
            self._seek_pending = None
            self._next_requested = False
            self._paused = False
            self._paused_since = 0.0
            self._item_limit = 0.0
            self._photo_only = False
            self._playlist_deadline = 0.0
            self._control_event.clear()
            self._playlist_index = 0
            self._playlist_total = 0
            self._playlist_skipped = 0
            self._last_skip_reason = ''

    async def stop(self):
        task = self._task
        if not task or task.done():
            await self.dashboard.stop()
            return False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        # Also stop the reporter when the stream is cancelled before its
        # coroutine reaches the normal cleanup block.
        await self.dashboard.stop()
        self._state = 'idle'
        pending, self._pending_upload_dir = self._pending_upload_dir, None
        if pending:
            # A task cancelled before its first scheduling tick never enters
            # its coroutine finally block. Explicitly free the orphan inbox.
            try:
                if pending.name.startswith('screen_inbox_') and pending.resolve().is_relative_to(self.s.config.data_dir.resolve()):
                    await asyncio.to_thread(shutil.rmtree, pending, True)
            except OSError:
                LOG.warning('Cannot remove cancelled MP4 inbox')
        self._task = None
        owner = getattr(self.s, 'call_owner', None)
        if owner:
            await owner.release('screen', self._lease_generation)
        return True

# MG_SCREEN_RECOVERY_62732: preserve video across transient disconnects.
from .screen_recovery_v62732 import install as _mg32_install_screen
_mg32_install_screen(Screen)
