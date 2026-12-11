"""One bounded synthesis job over stdin/stdout; no Telegram credentials needed."""
from __future__ import annotations
import asyncio
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parent))
from engine import Engine, MAX_INPUT


async def main():
    os.umask(0o077)
    try:
        os.nice(10)
    except (AttributeError,OSError):
        pass
    started = time.monotonic()
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT*12+8192)
        request = json.loads(raw)
        text = request['text']
        if not isinstance(text,str) or len(text)>MAX_INPUT:
            raise ValueError('input_out_of_range')
        async with asyncio.timeout(min(600,max(75,len(text)/30+50))):
            result = await Engine().render(text,Path.cwd(),str(request.get('hint','pt')))
    except Exception as exc:
        # No remote exception repr: it can contain user text, query parameters,
        # a service token, a proxy credential or an absolute private path.
        reason=str(exc) if type(exc).__name__=='Unavailable' else type(exc).__name__
        code=''.join(c for c in reason if c.isalnum() or c=='_')[:48]
        result = {'ok':False,'error':type(exc).__name__,'error_code':code or 'unknown'}
    result['elapsed'] = round(time.monotonic()-started,3)
    print(json.dumps(result,ensure_ascii=True),flush=True)
    return 0 if result['ok'] else 2


if __name__=='__main__':
    raise SystemExit(asyncio.run(main()))
