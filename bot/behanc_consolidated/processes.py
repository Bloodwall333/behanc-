"""Bounded subprocess lifetime, including cancellation of FFmpeg descendants."""
from __future__ import annotations
import asyncio
import json
import os
from pathlib import Path
import signal
import sys


async def terminate(proc):
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), 2)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()


async def extractor(payload, *, timeout=65):
    keys = ('PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'LD_LIBRARY_PATH',
            'SSL_CERT_FILE', 'SSL_CERT_DIR', 'PYTHONPATH')
    env = {k: os.environ[k] for k in keys if k in os.environ}
    env.update(PYTHONUNBUFFERED='1', OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1')
    worker = Path(__file__).with_name('extract_worker.py')
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(worker), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=env, start_new_session=True)
    try:
        os.setpriority(os.PRIO_PROCESS, proc.pid, 10)
    except (AttributeError, OSError):
        pass
    try:
        raw, _ = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode()), timeout)
        if len(raw) > 512 * 1024:
            raise ValueError('Extractor metadata limit exceeded')
        result = json.loads(raw)
        if proc.returncode or not isinstance(result, dict) or not result.get('ok'):
            raise ValueError('Media provider unavailable: ' + str(result.get('error', 'extractor'))[:60])
        return result['result']
    except (asyncio.CancelledError, asyncio.TimeoutError):
        await terminate(proc)
        raise
    finally:
        if proc.returncode is None:
            await terminate(proc)
