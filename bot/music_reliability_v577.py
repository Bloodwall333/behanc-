"""MediaGuard V5.7.7: conservative, keyless yt-dlp music reliability fixes.

This module is opt-in via an additive music_media.py hook. The existing public
HTTPS / network guard, no-auth policy, duration and size checks remain intact.
"""
from __future__ import annotations

import asyncio
from functools import lru_cache  # MG_AUDIO_RECOVERY_62730
import json
import logging
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

LOG = logging.getLogger('media_guard.music.recovery')
MAX_METADATA_BYTES = 2_500_000
_RETRYABLE = frozenset({'NETWORK', 'PROVIDER_5XX'})
_BLOCK_SECONDS = {'RATE_LIMIT': 900}
_PROVIDER_COOLDOWNS: dict[str, float] = {}


class MusicProviderError(ValueError):
    """Stable, human-readable music source failure with a machine code."""

    def __init__(self, code: str, message: str, *, retryable: bool = False,
                 fallback_allowed: bool = False):
        super().__init__(f'[{code}] {message}')
        self.code = code
        self.retryable = retryable
        self.fallback_allowed = fallback_allowed


def classify(stderr: str, returncode: int = 1) -> MusicProviderError:
    """Turn raw provider output into bounded, actionable and non-secret errors."""
    e = (stderr or '').lower()
    if any(x in e for x in ('no module named yt_dlp', 'no module named yt-dlp',
                            'no module named yt_dlp_ejs')):
        return MusicProviderError('DEPENDENCY', 'Missing yt-dlp components. Run .venv/bin/python -m pip install -U "yt-dlp[default]".')
    if ('ffmpeg' in e or 'ffprobe' in e) and any(x in e for x in
            ('not found', 'not installed', 'no such file', 'not available')):
        return MusicProviderError('FFMPEG_MISSING', 'FFmpeg or ffprobe is missing. Install both in Ubuntu.')
    if any(x in e for x in ('no supported javascript runtime', 'javascript runtime is not installed',
                           'javascript runtime was not found', 'missing javascript runtime',
                           'yt-dlp-ejs', 'failed to solve', 'n challenge solving failed',
                           'signature solving failed')):
        return MusicProviderError('JS_RUNTIME', 'YouTube JavaScript processing is unavailable. Update yt-dlp[default] and install Deno >=2.3 or Node >=22.')
    if any(x in e for x in ('sign in to confirm you’re not a bot', "sign in to confirm you're not a bot",
                           'confirm you are not a bot', 'unusual traffic', 'captcha')):
        return MusicProviderError('BOT_CHALLENGE', 'YouTube requires human verification. This request cannot be completed automatically.')
    if any(x in e for x in ('private video', 'this video is private', 'video is private', 'members-only',
                           'members only', 'premium subscribers')):
        return MusicProviderError('PRIVATE', 'This video is private or requires membership. Use a publicly available track.')
    if any(x in e for x in ('age-restricted', 'age restricted', 'confirm your age', 'inappropriate for some users')):
        return MusicProviderError('AGE_RESTRICTED', 'The video requires age verification; only public unrestricted tracks are supported.')
    if any(x in e for x in ('not available in your country', 'not available in your region', 'geo-restricted',
                           'not available in your location')):
        return MusicProviderError('REGION', 'The video is not available in the server region.')
    if any(x in e for x in ('copyright claim', 'copyright reasons', 'copyright grounds')):
        return MusicProviderError('RIGHTS', 'The video is blocked due to rights restrictions.')
    if any(x in e for x in ('http error 429', 'http 429', 'status code 429', 'too many requests',
                           '429: too many requests', 'rate limited')):
        return MusicProviderError('RATE_LIMIT', 'The provider is limiting requests (HTTP 429). Music source pauses for 15 minutes.')
    if any(x in e for x in ('http error 403', 'http 403', '403 forbidden', '403: forbidden',
                           'status code 403', 'access denied', 'forbidden (403)')):
        return MusicProviderError('HTTP_403', 'The provider denied media access (HTTP 403). No repeated downloads will be attempted.')
    if any(x in e for x in ('http error 404', 'http 404', '404 not found', 'video unavailable',
                           'this video is unavailable', 'video has been removed', 'video does not exist')):
        return MusicProviderError('UNAVAILABLE', 'The video is unavailable, deleted, or its URL is invalid.')
    if any(x in e for x in ('requested format is not available', 'format is not available',
                           'no video formats found', 'no formats found')):
        return MusicProviderError('FORMAT', 'The selected audio format is unavailable.', fallback_allowed=True)
    if any(x in e for x in ('http error 500', 'http error 502', 'http error 503', 'http error 504',
                           'bad gateway', 'service unavailable', 'gateway timeout')):
        return MusicProviderError('PROVIDER_5XX', 'The media provider is temporarily unavailable; retry later.', retryable=True)
    if any(x in e for x in ('timed out', 'connection reset', 'connection aborted',
                           'temporary failure in name resolution', 'name resolution failed',
                           'network is unreachable', 'remote end closed connection',
                           'ssl: wrong version', 'unexpected eof', 'connection refused')):
        return MusicProviderError('NETWORK', 'The network request failed temporarily; try again.', retryable=True)
    if any(x in e for x in ('unsupported url', 'unsupported url:', 'unsupported url ', 'url is not supported')):
        return MusicProviderError('UNSUPPORTED', 'This address is not supported. Try a public YouTube or SoundCloud link.')
    return MusicProviderError('SOURCE_ERROR', 'The provider could not retrieve this track. Check the link, dependencies and music diagnostics.')


def provider_for(args: list[str]) -> str:
    query = args[-1] if args else ''
    if query.startswith('ytsearch') or 'youtu.be' in query or 'youtube.com' in query:
        return 'youtube'
    if 'soundcloud.com' in query:
        return 'soundcloud'
    return 'other'


@lru_cache(maxsize=8)
def _version_ok(cmd: str, min_major: int, min_minor: int = 0) -> bool:
    exe = shutil.which(cmd)
    if not exe:
        return False
    try:
        output = subprocess.run([exe, '--version'], capture_output=True, text=True,
                                timeout=3, check=False).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False
    match = re.search(r'(\d+)\.(\d+)', output)
    return bool(match and tuple(map(int, match.groups())) >= (min_major, min_minor))


def runtime_args(provider: str) -> list[str]:
    """Enable supported local JS runtimes; never fetch remote components."""
    if provider != 'youtube':
        return []
    prefer = os.getenv('MUSIC_JS_RUNTIME', 'auto').strip().lower()
    if prefer == 'off':
        return []
    if prefer not in ('auto', 'node', 'deno'):
        LOG.warning('Ignoring invalid MUSIC_JS_RUNTIME setting')
        prefer = 'auto'
    if prefer in ('auto', 'deno') and _version_ok('deno', 2, 3):
        return []  # Deno is enabled by default in yt-dlp.
    if prefer in ('auto', 'node') and _version_ok('node', 22):
        return ['--js-runtimes', 'node']
    return []


def _safe_args(args: list[str], provider: str) -> list[str]:
    # Existing MediaGuard commands suppress yt-dlp warnings, including useful
    # JS/EJS diagnostics. Capture them on stderr for accurate classification.
    values = [value for value in args if value != '--no-warnings'] if provider == 'youtube' else list(args)
    if provider == 'youtube':
        flags = runtime_args(provider)
        if flags:
            delim = values.index('--') if '--' in values else len(values)
            values[delim:delim] = flags
    return values


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try: proc.kill()
        except ProcessLookupError: pass


def _cleanup_retry(cwd: Path | None):
    """Discard partial files from a failed transfer, not any other user data."""
    if not cwd:
        return
    path = Path(cwd)
    for item in path.iterdir():
        if item.is_file() and (item.name.startswith('voice.') or item.name.startswith('track.')):
            item.unlink(missing_ok=True)


async def reliable_command(args: list[str], *, timeout: int, cwd: Path | None = None) -> bytes:
    """Network-guarded subprocess, bounded output, retry on transient failures only."""
    from .network_safety import child_environment
    args = list(args)
    provider = provider_for(args)
    delay = _PROVIDER_COOLDOWNS.get(provider, 0) - time.monotonic()
    if delay > 0:
        raise MusicProviderError('RATE_LIMIT', f'{provider.title()} temporarily rate-limited. Retry in {int(delay) + 1}s.')
    values = await asyncio.to_thread(_safe_args, args, provider)
    # MG_LATENCY_62728_MUSIC: metadata only; never shorten media downloads/voice.
    metadata_lookup = '--dump-single-json' in args
    if metadata_lookup:
        try:
            metadata_budget = int(os.getenv('MG_MUSIC_METADATA_TIMEOUT', '90'))
        except ValueError:
            metadata_budget = 90
        # Callers' own deadlines win; the env value is only a ceiling.
        timeout = max(8, min(int(timeout), metadata_budget))
    attempts = 2
    for attempt in range(attempts):
        argv = [sys.executable, '-m', 'bot.download_worker', *values]
        env = dict(child_environment(), PYTHONPATH=str(Path(__file__).resolve().parent.parent))
        try:
            proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=str(cwd) if cwd else None,
                start_new_session=True, env=env)
        except (OSError, FileNotFoundError) as exc:
            raise MusicProviderError('DEPENDENCY', 'Cannot start the download worker. Check the Python environment.') from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.CancelledError:
            _kill(proc)
            await proc.communicate()
            raise
        except asyncio.TimeoutError as exc:
            _kill(proc)
            await proc.communicate()
            error = MusicProviderError('TIMEOUT', 'Music provider did not respond within the time limit. Try later.')
            # A lookup that ran out of time is slow, not broken: starting over loses the work done.
            if attempt + 1 < attempts and not metadata_lookup:
                _cleanup_retry(cwd)
                await asyncio.sleep(0.8)
                continue
            LOG.warning('MG_LATENCY_62728_MUSIC metadata=%s timeout_sec=%.2f provider=%s',
                        metadata_lookup, float(timeout), provider)
            raise error from exc
        if '--dump-single-json' in args and len(out) > MAX_METADATA_BYTES:
            raise MusicProviderError('METADATA_LIMIT', 'The provider returned unusually large metadata.')
        if not proc.returncode:
            _PROVIDER_COOLDOWNS.pop(provider, None)
            return out
        diagnostic = err.decode('utf-8', errors='replace')[-2600:]
        failure = classify(diagnostic, proc.returncode)
        LOG.warning('music yt-dlp provider=%s code=%s exit=%s attempt=%s',
                    provider, failure.code, proc.returncode, attempt + 1)
        if failure.code in _BLOCK_SECONDS and provider != 'other':
            _PROVIDER_COOLDOWNS[provider] = time.monotonic() + _BLOCK_SECONDS[failure.code]
        if not failure.retryable or attempt + 1 >= attempts:
            raise failure
        _cleanup_retry(cwd)
        await asyncio.sleep(0.8 + random.random() * 0.6)
    raise MusicProviderError('SOURCE_ERROR', 'Music provider did not complete the request.')


def install(namespace: dict):
    """Attach only to music_media.command; all other bot modules stay untouched."""
    required = ('MusicError', 'MusicMedia', 'command')
    if any(item not in namespace for item in required):
        raise RuntimeError('MediaGuard music module has changed; reliability patch not compatible.')
    old = namespace['command']
    if getattr(old, '__module__', '') == __name__:
        return
    namespace['command'] = reliable_command
    LOG.info('V5.7.7 music reliability enabled (provider error categories and conservative retries)')
