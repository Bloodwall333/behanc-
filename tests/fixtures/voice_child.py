"""Deterministic subprocess fixture; never imports a Telegram or native library."""
import asyncio
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys


def emit(**event):
    print(json.dumps(event), flush=True)


async def main():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    reader = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    boot = json.loads(await reader.readline())
    if '--secret-log' in sys.argv:
        secret = boot['settings']['session_string']
        middle = len(secret)//2
        os.write(2, secret[:middle].encode())
        await asyncio.sleep(.05)
        os.write(2, secret[middle:].encode()+b'\n')
    connected = False

    async def heartbeat():
        while True:
            emit(event='heartbeat', connected=connected, resources={'rss_mb': 10})
            await asyncio.sleep(.04)
    heart = asyncio.create_task(heartbeat())
    emit(event='ready', versions={'fixture': True})
    try:
        while raw := await reader.readline():
            request = json.loads(raw)
            if '--crash' in sys.argv:
                child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
                Path(boot['data_dir'], 'fixture_child.pid').write_text(str(child.pid))
                os.kill(os.getpid(), signal.SIGSEGV)
            if '--hang' in sys.argv:
                await asyncio.sleep(120)
            if '--flood' in sys.argv:
                emit(event='result', id=request['id'], ok=False, error_type='FloodWait', retry_after=500)
                continue
            connected = request['op'] != 'leave'
            emit(event='result', id=request['id'], ok=True, connected=connected, value={'fixture': True})
    finally:
        heart.cancel()
        await asyncio.gather(heart, return_exceptions=True)

asyncio.run(main())
