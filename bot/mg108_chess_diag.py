"""BEHANC v6.28.08: narrowly scoped prewarm exception diagnostics.

Never displays credentials or full URLs. Exception messages can contain provider
errors; report only short, redacted excerpts plus traceback *locations*.
"""
from __future__ import annotations

import os
import re
import ssl
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

TOKEN = re.compile(r'\b\d{5,15}:[A-Za-z0-9_-]{20,}\b')
KEY = re.compile(r'(?<!\w)(?:sk-or-v1-|sk-|gsk_|AIza|AQ\.)[A-Za-z0-9_-]{8,}')
AUTH = re.compile(r'(?i)(?:Bearer|Basic)\s+[A-Za-z0-9_./=+-]{8,}')
URL = re.compile(r'https?://[^\s\)\]\}"\']+', re.I)
SECRET = re.compile(r'(?i)(\b(?:api[_-]?key|token|password|secret|authorization|session[_-]?string)\b\s*[=:]\s*)[^\s,;]+')


def safe_detail(value: object, limit: int = 200) -> str:
    try:
        raw = str(value)
    except Exception:
        raw = '<unprintable>'
    # A URL path or query might contain a signed Mini App token.
    raw = URL.sub(lambda match: '[URL:' + (urlparse(match.group()).hostname or 'unknown')[:75] + ']', raw)
    raw = TOKEN.sub('[BOT_TOKEN]', raw)
    raw = KEY.sub('[API_KEY]', raw)
    raw = AUTH.sub('[AUTH]', raw)
    raw = SECRET.sub(r'\1[REDACTED]', raw)
    return ' '.join(raw.split())[:limit] or '<empty>'


def describe_failure(exc: BaseException) -> str:
    """Summarize original error and chained cause without exposing URLs/keys."""
    try:
        parts = []
        seen = set()
        current = exc
        for _ in range(3):
            if current is None or id(current) in seen:
                break
            seen.add(id(current))
            tb = current.__traceback__
            while tb is not None and tb.tb_next is not None:
                tb = tb.tb_next
            loc = ''
            if tb is not None:
                loc = f' @ {Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}'
            parts.append(type(current).__name__ + ': ' + safe_detail(current, 160) + loc)
            current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        return ' <= '.join(parts)[:520]
    except Exception:
        return 'RuntimeError: detail_unavailable'


def check_https_endpoint(url: str, timeout: float = 5.0) -> str:
    """Explicit local diagnostic. Never logs the configured secret URL."""
    parsed = urlparse(url)
    host = parsed.hostname or ''
    if parsed.scheme != 'https' or not host:
        return 'INVALID_URL: HTTPS is required by Telegram Mini Apps'
    if host in {'localhost', '127.0.0.1', '0.0.0.0', '::1'}:
        return 'LOCALHOST_ONLY: Mini Apps require a public HTTPS hostname'
    try:
        request = Request(url, headers={'User-Agent':'BEHANC-Chess-Diagnostics/1.0'}, method='HEAD')
        with urlopen(request, timeout=timeout, context=ssl.create_default_context()) as response:
            return f'HTTPS_OK | host={host} | HTTP={response.status}'
    except Exception as exc:
        return f'HTTPS_FAILURE | host={host} | {describe_failure(exc)}'


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description='Read-only Mini Chess HTTPS diagnostic; never displays API keys')
    parser.add_argument('--root', default=str(Path(__file__).resolve().parents[2 if 'behanc_maintenance' in Path(__file__).parts else 1]))
    args = parser.parse_args()
    print('BEHANC 6.28.08 | Chess HTTPS configuration check (read only)')
    config = dict(os.environ)
    env_file = Path(args.root) / '.env'
    if env_file.is_file():
        try:
            from dotenv import dotenv_values
            # Local environment takes precedence. No values are printed.
            file_cfg = dict(dotenv_values(env_file))
            config = {**{k:v for k,v in file_cfg.items() if v is not None}, **config}
            print('DOTENV | loaded without displaying secrets')
        except (OSError,ImportError,UnicodeError) as exc:
            print('DOTENV | unavailable |', type(exc).__name__)
    found = 0
    for key in sorted(config):
        if ('CHESS' not in key.upper() and 'MINIAPP' not in key.upper()) or ('URL' not in key.upper() and 'HTTPS' not in key.upper()):
            continue
        value = config[key]
        if not isinstance(value,str) or not value.startswith(('https://', 'http://')):
            print(key, '| NON_URL_VALUE (not displayed)')
            continue
        found += 1
        print(key, '|', check_https_endpoint(value))
    if not found:
        print('NO_CHESS_HTTPS_URL_IN_ENV | inspect chess runtime config; do not expose tokens')
    print('CHECK: backend listener, public tunnel/domain, TLS certificate, URL expiry, firewall')


if __name__ == '__main__':
    main()
