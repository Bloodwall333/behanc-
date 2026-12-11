"""Move editorial yt-dlp operations into disposable, guarded child processes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

from .network_safety import child_environment, install_download_guard


def content_operation(op, **payload):
    with tempfile.TemporaryDirectory(prefix='mg_editorial_worker_') as temporary:
        folder = Path(temporary)
        request = dict(payload, op=op, output=str(folder / 'result.mp4'))
        env = dict(child_environment(), TMPDIR=temporary)
        process = subprocess.Popen([sys.executable, '-m', 'bot.content_worker'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(Path(__file__).resolve().parent.parent), env=env, start_new_session=True)
        try:
            stdout, stderr = process.communicate(json.dumps(request).encode(), timeout=35 if op == 'search' else 170)
            if process.returncode or len(stdout) > 100000:
                raise RuntimeError('Guarded video source failed or exceeded its limits.')
            result = json.loads(stdout)
            if not result.get('ok'):
                raise RuntimeError(str(result.get('error_type') or 'VideoSourceUnavailable'))
            if op == 'search':
                return result['items']
            output = folder / 'result.mp4'
            if not output.is_file() or not 0 < output.stat().st_size <= payload['max_bytes']:
                raise ValueError('Editorial video exceeds the output size limit.')
            return output.read_bytes()
        finally:
            # Kill descendants even after a clean parent exit or timeout.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if process.returncode is None:
                process.communicate()


if __name__ == '__main__':
    protocol = sys.stdout
    sys.stdout = sys.stderr
    try:
        request = json.loads(sys.stdin.buffer.readline(16385))
        install_download_guard()
        from .online_content import OnlineContent
        if request['op'] == 'search':
            result = OnlineContent._yt_search_impl(request['queries'], request.get('kind', 'edits'), request.get('headline'))
            response = dict(ok=True, items=result)
        elif request['op'] == 'download':
            data = OnlineContent._yt_download_impl(request['url'], request['max_bytes'],
                request.get('kind', 'edits'), trusted=request.get('trusted', False))
            Path(request['output']).write_bytes(data)
            response = dict(ok=True)
        else:
            raise ValueError('Unknown editorial source operation.')
    except Exception as exc:
        response = dict(ok=False, error_type=type(exc).__name__)
    protocol.write(json.dumps(response))
    protocol.flush()
