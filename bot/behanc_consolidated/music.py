"""Track ownership, cancellation-safe native RPC and a truthful recovery clock."""
from __future__ import annotations
import asyncio
import logging
import math
from pathlib import Path
import re
import shutil
import time

LOG = logging.getLogger('behanc.music.continuity')


def control_lock(music):
    lock = getattr(music, '_behanc_music_control_lock', None)
    if lock is None:
        lock = music._behanc_music_control_lock = asyncio.Lock()
    return lock


async def play_music_track(music, track, file, **options):
    async with control_lock(music):
        if (music.current is not track or music._request_skip
                or music.state not in ('loading', 'playing')):
            return False
        await music.s.voice.driver.play_audio(music.chat_id, file, **options)
        return music.current is track and not music._request_skip


async def change_pause(music, *, resume=False):
    track = music.current
    expected = 'paused' if resume else 'playing'
    async with control_lock(music):
        if track is None or music.current is not track or music.state != expected or music._request_skip:
            return False
        driver = music.s.voice.driver
        await (driver.resume(music.chat_id) if resume else driver.pause(music.chat_id))
        if music.current is not track or music._request_skip:
            return False
        if resume:
            music._played += music._pause_at - music._started
            music._started = time.monotonic()
            music._pause_at = 0.0
            music.state = 'playing'
        else:
            music._pause_at = time.monotonic()
            music.state = 'paused'
        return True


async def native_rpc(driver, operation, values):
    """Cancellation of a UI/download task must not kill a playing voice worker.

    The existing transaction retains its original lock and startup/RPC timeout.
    We wait for its acknowledgement before propagating cancellation, so cleanup
    cannot remove a file while a late play command is still about to open it.
    """
    task = asyncio.create_task(driver._behanc_rpc_transaction(operation, **values),
                               name='behanc_native_transaction:' + str(operation))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            error = task.exception()
            if error:
                LOG.warning('Cancelled caller: native transaction finished with %s', type(error).__name__)
        raise


def connection_lost(music):
    driver = getattr(music.s.voice, 'driver', None)
    music._behanc_lost_driver = (id(driver), getattr(driver, '_generation', None))
    music._behanc_resume_offset = music._elapsed()


def connection_needs_restart(music, gap):
    driver = getattr(music.s.voice, 'driver', None)
    previous = getattr(music, '_behanc_lost_driver', None)
    current = (id(driver), getattr(driver, '_generation', None))
    return bool(gap >= 2 and not music._request_skip and driver is not None and (
        previous is not None and current != previous or getattr(driver, '_media_kind', '') != 'play_audio'))


def note_eof(music, chat):
    if (chat != music.chat_id or music.current is None or music.state != 'playing'
            or music._request_skip or music._elapsed() < 3):
        return True
    now = time.monotonic()
    previous = getattr(music, '_behanc_eof', None)
    if previous and previous[0] is music.current and now - previous[1] < 5:
        return True
    music._behanc_eof = (music.current, now)
    music._behanc_resume_offset = music._elapsed()
    return False


async def recover_music(music, track):
    current_task = asyncio.current_task()
    try:
        if music._request_skip or music.current is not track or music.state != 'playing':
            return
        file = music._audio_file
        if not file or not Path(file).is_file():
            music._request_skip = True
            return
        driver = music.s.voice.driver
        if not music.s.voice.connected or not driver or not driver.connected:
            music._audio_resume_pending = True
            return
        duration = float(music._play_duration(track))
        offset = float(getattr(music, '_behanc_resume_offset', music._elapsed()))
        if not math.isfinite(offset) or not math.isfinite(duration):
            raise ValueError('Invalid music recovery position')
        offset = min(max(0.0, offset - .2), max(0.0, duration - 3))
        if duration - offset <= 6:
            music._request_skip = True
            return
        if music._audio_recover_attempts >= music._audio_recover_limit:
            music._request_skip = True
            return
        music._audio_recover_attempts += 1
        music._audio_recover_after = time.monotonic() + 8
        try:
            if not await play_music_track(music, track, file, start_seconds=offset):
                return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOG.warning('Audio recovery could not be confirmed: %s', type(error).__name__)
            if music.current is track and not music._request_skip:
                music._audio_resume_pending = music._audio_recover_attempts < music._audio_recover_limit
                music._request_skip = not music._audio_resume_pending
            return
        if music.current is track and not music._request_skip and music.state == 'playing':
            # Time spent offline/preparing a replacement is not played audio.
            music._played = offset
            music._started = time.monotonic()
            music._pause_at = 0.0
            music._audio_resume_pending = False
            music._behanc_resume_offset = offset
            LOG.info('Audio recovery acknowledged; playback clock rebased at %.2fs', offset)
    finally:
        if getattr(music, '_audio_recover_task', None) is current_task:
            music._audio_recover_task = None


async def cleanup_music(music):
    # Cancel callers; native_rpc keeps any dispatched transaction owned and
    # bounded until its acknowledgement. Only then retire the source folder.
    current = asyncio.current_task()
    jobs = []
    for name in ('_audio_recover_task', '_prepare'):
        job = getattr(music, name, None)
        if job and job is not current and not job.done():
            job.cancel()
            jobs.append(job)
    if jobs:
        await asyncio.gather(*jobs, return_exceptions=True)
    music._audio_recover_task = music._prepare = None
    folder, music._folder = music._folder, None
    if folder:
        retired = getattr(music, '_behanc_audio_retired', None)
        if retired is None:
            retired = music._behanc_audio_retired = []
        if folder not in retired:
            retired.append(folder)


async def drain_music_files(music):
    root = Path(music.s.config.data_dir).resolve()
    pending = list(getattr(music, '_behanc_audio_retired', []))
    music._behanc_audio_retired = []
    for folder in pending:
        path = Path(folder)
        if path.is_symlink() or path.resolve().parent != root or not re.fullmatch(r'music_(?:next_)?[a-zA-Z0-9_]{8}', path.name):
            continue
        # Called only after a successful silence/replacement ACK. Neither a
        # timeout nor a cancelled transaction grants this release boundary.
        await asyncio.to_thread(shutil.rmtree, path, True)
