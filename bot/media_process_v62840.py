"""Killable, output-bounded metadata process; safe environment, no shell."""
import asyncio
import os
from pathlib import Path
import signal
import sys

_GATE = asyncio.Lock()
_WAITING = 0

async def metadata(url, *, limit, maximum, timeout):
    global _WAITING
    from .music_media import MusicError
    if _WAITING >= 3:
        raise MusicError('A consulta de playlists está ocupada. Tente após o pedido atual.')
    _WAITING += 1
    try:
        async with asyncio.timeout(timeout):
            async with _GATE:
                return await _metadata(url, limit=limit, maximum=maximum, timeout=timeout)
    finally:
        _WAITING -= 1


async def _metadata(url, *, limit, maximum, timeout):
    from .network_safety import child_environment
    from .music_media import MusicError
    proc = await asyncio.create_subprocess_exec(sys.executable, '-m',
        'bot.soundcloud_worker_v62840', '--url', url, '--limit', str(limit),
        '--maximum', str(maximum), stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True,
        cwd=str(Path(__file__).resolve().parent.parent),
        env=dict(child_environment(), PYTHONPATH=str(Path(__file__).resolve().parent.parent)))

    async def collect(stream, limit):
        out = bytearray()
        while part := await stream.read(16384):
            out.extend(part)
            if len(out) > limit:
                raise MusicError('Resposta de metadados acima do limite.')
        return bytes(out)

    readers = [asyncio.create_task(collect(proc.stdout, 250000)),
               asyncio.create_task(collect(proc.stderr, 64000))]
    try:
        async with asyncio.timeout(timeout):
            out, _ = await asyncio.gather(*readers)
            code = await proc.wait()
        if code:
            raise MusicError('O provedor recusou os metadados.')
        return out
    finally:
        # Kill descendants even if the metadata parent already exited.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        for task in readers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        await proc.wait()
