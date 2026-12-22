"""Stream focus: while /screen or music is on air, everything else yields the CPU.

On a tablet the call encodes video in software. Any other heavy process the
bot starts at the same time (FFmpeg for a /play prefetch, yt-dlp for another
command, Whisper, a converter) competes with that encoder and the picture
stutters for everyone in the call.

While the screen is preparing, connecting, live or recovering, or a song plays:

* every child process the bot starts gets nice +15, unless it belongs to the
  screen itself or is the voice worker. Nothing is blocked or cancelled; it
  just runs when the stream leaves CPU free;
* the state is visible on the console status line.

When the stream ends, new processes start at normal priority again.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import subprocess

LOG = logging.getLogger('behanc.stream_focus')
ON_AIR = ('preparing', 'connecting', 'live', 'recovering')
NICE = 15

screen_context = contextvars.ContextVar('behanc_screen_owned', default=False)
_focus = [False]
_installed = [False]


def active() -> bool:
    return _focus[0]


def _protected(args) -> bool:
    text = ' '.join(map(str, args)) if isinstance(args, (list, tuple)) else str(args)
    return 'voice_worker' in text or '-m behanc' in text  # not the install folder's name


def _lower(pid: int) -> None:
    try:
        os.setpriority(os.PRIO_PROCESS, pid, NICE)
    except (OSError, AttributeError):
        pass


def _install_spawn_hook() -> None:
    original = subprocess.Popen.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        if _focus[0] and not screen_context.get():
            command = args[0] if args else kwargs.get('args', '')
            if not _protected(command):
                _lower(self.pid)

    subprocess.Popen.__init__ = init
    spawn = asyncio.create_subprocess_exec

    async def create(*args, **kwargs):  # uvloop starts processes without subprocess.Popen
        process = await spawn(*args, **kwargs)
        if _focus[0] and not screen_context.get() and not _protected(args):
            _lower(process.pid)
        return process

    asyncio.create_subprocess_exec = create


def _mark_screen(screen) -> None:
    """Everything the screen does runs in a context marked as its own."""
    klass = type(screen)
    for name in ('_broadcast', 'start', 'start_uploaded', '_play_with_profile', 'seek'):
        method = getattr(klass, name, None)
        if method is None or getattr(method, '_behanc_focus', False) or not asyncio.iscoroutinefunction(method):
            continue

        async def owned(self, *args, __method=method, **kwargs):
            token = screen_context.set(True)
            try:
                return await __method(self, *args, **kwargs)
            finally:
                screen_context.reset(token)

        owned._behanc_focus = True
        setattr(klass, name, owned)


async def _watch(service) -> None:
    from . import console
    while True:
        screen = getattr(service, 'screen', None)
        state = getattr(screen, '_state', 'idle')
        on = state in ON_AIR or getattr(getattr(service, 'music', None), 'state', '') == 'playing'
        if on != _focus[0]:
            _focus[0] = on
            LOG.info('Stream focus %s · state=%s', 'on' if on else 'off', state,
                     extra={'tui': True} if state in ON_AIR else {})
            shown = console.get()
            if shown is not None:
                shown.set('tela', 'ao vivo' if state in ON_AIR else None)
        await asyncio.sleep(1.0)


def install(service):
    if _installed[0] or os.environ.get('BEHANC_STREAM_FOCUS', '1').strip().lower() in ('0', 'off', 'false', 'no'):
        return None
    _installed[0] = True
    _install_spawn_hook()
    screen = getattr(service, 'screen', None)
    if screen is not None:
        _mark_screen(screen)
    return asyncio.create_task(_watch(service), name='behanc_stream_focus')
