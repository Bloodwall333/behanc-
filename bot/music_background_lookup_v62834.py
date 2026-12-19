"""Background metadata execution; no shell, guarded and group-reaped.

Only the source lookup process has lowered priority, not voice/audio/video.
"""
from __future__ import annotations
import asyncio
import logging
import os
from pathlib import Path
import signal
import sys
from .network_safety import child_environment

LOG = logging.getLogger('media_guard.music.lookup34')
MAX_JSON = 2_500_000

async def metadata_command(args, *, timeout):
    from .music_media import MusicError
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, '-m', 'bot.music_background_worker_v62834', *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            env=dict(child_environment(), PYTHONPATH=str(Path(__file__).resolve().parent.parent)))
    except (OSError, FileNotFoundError) as exc:
        raise MusicError('Music search could not start. Try again in a moment.') from exc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try: os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError: pass
        await proc.communicate()
        raise
    if len(stdout) > MAX_JSON:
        raise MusicError('A fonte retornou metadados acima do limite permitido.')
    if proc.returncode:
        # Never include URLs with signatures/cookies in logs.
        LOG.warning('MG34 SEARCH | background_process_failed | rc=%d',proc.returncode)
        raise MusicError('The music source did not answer. Try again or send a public link.')
    return stdout
