"""BEHANC 6.29.03: narrow yt-dlp metadata/YouTube compatibility guards.

No voice-driver replacement. No credentials, cookies, authentication workarounds,
network redirects to third-party sites or unrestricted network retries.
"""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import re
import time
from urllib.parse import parse_qs, urlsplit

LOG = logging.getLogger('behanc.youtube62903')
MARK = '_behanc_youtube62903'
VIDEO_ID = re.compile(r'^[A-Za-z0-9_-]{11}$')


def canonical_youtube(value: str) -> str | None:
    """Normalize only trusted HTTPS YouTube video URLs; reject ambiguous URLs."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        uri = urlsplit(value.strip())
        if (uri.scheme != 'https' or uri.username is not None or uri.password is not None
                or uri.port not in (None, 443)):
            return None
        host = (uri.hostname or '').lower()
        if host == 'youtu.be':
            vid = uri.path.strip('/')
        elif host in ('www.youtube.com', 'youtube.com', 'm.youtube.com', 'music.youtube.com'):
            path = uri.path.strip('/')
            if path == 'watch':
                vid = (parse_qs(uri.query).get('v') or [''])[0]
            elif path.startswith(('shorts/', 'live/')):
                vid = path.split('/')[1] if len(path.split('/')) == 2 else ''
            else:
                return None
        else:
            return None
        return 'https://www.youtube.com/watch?v=' + vid if VIDEO_ID.fullmatch(vid) else None
    except ValueError:
        return None


def _version_supports_ejs():
    try:
        from yt_dlp.version import __version__ as version
        return tuple(int(p) for p in version.split('.')[:3]) >= (2025, 11, 12)
    except (ImportError, ValueError, AttributeError):
        return False


def _ejs_available():
    try:
        return importlib.util.find_spec('yt_dlp_ejs') is not None
    except (ImportError, ValueError):
        return False


def prepare_reliability(reliability):
    """Supply official EJS scripts only with a verified JS runtime and new yt-dlp.

    An existing local 'yt_dlp_ejs' installation always wins. Runs within the
    existing supervised downloader with the existing strict network guard.
    """
    previous = getattr(reliability, '_safe_args', None)
    if not callable(previous) or getattr(previous, MARK, False):
        return False

    def safe_args(args, provider):
        values = list(previous(args, provider))
        if provider != 'youtube' or os.environ.get('BEHANC_YOUTUBE_EJS', 'auto').lower() == 'off':
            return values
        if _ejs_available() or not _version_supports_ejs():
            return values
        if not (reliability._version_ok('deno', 2, 3) or reliability._version_ok('node', 22)):
            return values
        if '--remote-components' in values:
            return values
        where = values.index('--') if '--' in values else len(values)
        values[where:where] = ['--remote-components', 'ejs:github']
        return values

    setattr(safe_args, MARK, True)
    reliability._safe_args = safe_args
    return True


def install(namespace):
    """Call once at end of bot.music_media, after all historical installers."""
    klass = namespace.get('MusicMedia')
    source_query = namespace.get('source_query')
    command = namespace.get('command')
    if not isinstance(klass, type) or not callable(source_query) or not callable(command):
        raise RuntimeError('BEHANC 62903: missing MusicMedia/source_query/command')

    previous_source = source_query
    if getattr(previous_source, MARK, False):
        return
    def source(value):
        normalized = canonical_youtube(value)
        # Preserve existing URL policy for validation: no new URL scheme or host.
        return previous_source(normalized if normalized else value)
    setattr(source, MARK, True)
    namespace['source_query'] = source

    old_init = klass.__init__
    if not getattr(old_init, MARK, False):
        def init(self, *args, **kwargs):
            old_init(self, *args, **kwargs)
            # Does not override existing explicit duration settings.
            if 'MUSIC_MAX_DURATION_SECONDS' not in os.environ and getattr(self, 'max_duration', None) == 1200:
                self.max_duration = 3600
        setattr(init, MARK, True)
        klass.__init__ = init

    old_cmd = command
    async def guarded_command(args, *, timeout, cwd=None):
        # Existing per-provider cooldown, network guard and error categories remain.
        direct = (isinstance(args, list) and args and
                  canonical_youtube(str(args[-1])) is not None)
        metadata = '--dump-single-json' in args if isinstance(args, list) else False
        try:
            return await old_cmd(args, timeout=timeout, cwd=cwd)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not (direct and metadata and getattr(exc, 'retryable', False) and
                    getattr(exc, 'code', '') in ('NETWORK', 'PROVIDER_5XX')):
                raise
            # One extra attempt for transient transport errors only, not 403/429,
            # not denial, private video or missing JS runtime. Never loop.
            await asyncio.sleep(0.65)
            return await old_cmd(args, timeout=timeout, cwd=cwd)
    setattr(guarded_command, MARK, True)
    namespace['command'] = guarded_command

    # Attach to reliability helper if the installed implementation exposes its
    # well-known safe argument hook, otherwise keep the existing pipeline intact.
    try:
        from . import music_reliability_v577 as reliability
        prepare_reliability(reliability)
    except ImportError:
        LOG.info('External JS support skipped: legacy reliability component missing')

    LOG.info('BEHANC 62903 | YouTube metadata normalization, conservative EJS, duration<=60min')
