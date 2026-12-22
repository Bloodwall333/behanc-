"""The call engine on an unstable connection: real worker process, faked Telegram."""
import asyncio
import fcntl
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import voice_worker_p3 as worker
from bot.voice import VoiceController, VoiceSettings
from bot.voice_process import VoiceProcessDriver, WorkerUnavailable

ROOT = str(Path(__file__).resolve().parent.parent)
SETTINGS = VoiceSettings(1, 'hash', 'session', -100)
WORKER = f'''
import asyncio, os, sys
sys.path.insert(0, {ROOT!r})
from bot import voice_worker_p3 as w
async def start(self): return {{}}
async def execute(self, request):
    op = request['op']
    if op == 'participants': await asyncio.sleep(30)
    if op == 'join': self.connected = True
    if op == 'play_audio': return {{'kind': op, 'nice': os.getpriority(os.PRIO_PROCESS, 0)}}
    return {{}}
w.NativeEngine.start, w.NativeEngine.execute = start, execute
raise SystemExit(asyncio.run(w.worker()))
'''


def test_a_hanging_status_query_never_blocks_or_kills_playback(tmp_path):
    async def go():
        driver = VoiceProcessDriver(SETTINGS, tmp_path, worker_command=[sys.executable, '-c', WORKER])
        try:
            await driver.join(-100)
            driver.rpc_timeout = 2
            query = asyncio.create_task(driver.participants(-100))
            await asyncio.sleep(.2)
            started = time.monotonic()
            await driver.play_audio(-100, 'x')
            await driver.pause(-100)
            assert time.monotonic() - started < 1
            with pytest.raises(WorkerUnavailable):
                await query
            assert driver.alive and driver.connected and driver._generation == 1 and not driver.budget.wait
            await driver.play_audio(-100, 'x')
        finally:
            await driver.close()
    asyncio.run(go())


class Binding:
    def __init__(self):
        self.live, self.stopped = {-100}, 0

    async def calls(self):
        return dict.fromkeys(self.live)

    async def stop(self, chat_id):
        self.stopped += 1
        self.live.discard(chat_id)


def engine(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(worker, 'emit', lambda **event: events.append(event))
    item = worker.NativeEngine(SETTINGS, tmp_path, 1, 30)
    cache = SimpleNamespace(_call_participants_cache={-100: 'old source'})

    async def library(chat_id, info):
        return None
    item.calls = SimpleNamespace(_binding=Binding(), _wait_connect={}, _handle_connection_changed=library,
                                 _app=SimpleNamespace(_bind_client=SimpleNamespace(_cache=cache)))
    item.connected = True
    item._watch_connection()
    return item, events, cache


def state(name):
    return SimpleNamespace(state=SimpleNamespace(name=name))


def test_a_dead_connection_is_reported(monkeypatch, tmp_path):
    item, events, cache = engine(monkeypatch, tmp_path)
    asyncio.run(item.calls._handle_connection_changed(-100, state('CONNECTED')))
    assert item.connected and not events
    asyncio.run(item.calls._handle_connection_changed(-100, state('TIMEOUT')))
    assert not item.connected and item.calls._binding.stopped == 1
    assert events == [{'event': 'disconnected', 'reason': 'connection_timeout'}]
    assert not cache._call_participants_cache


def test_a_join_in_progress_and_a_replaced_connection_are_not_losses(monkeypatch, tmp_path):
    item, events, _ = engine(monkeypatch, tmp_path)
    asyncio.run(item.calls._handle_connection_changed(-100, state('CLOSED')))
    item.calls._wait_connect[-100] = object()
    asyncio.run(item.calls._handle_connection_changed(-100, state('FAILED')))
    assert item.connected and not events


def test_the_library_still_has_the_hooks_we_use():
    pytest.importorskip('pytgcalls')
    from pytgcalls import PyTgCalls
    from pytgcalls.mtproto.client_cache import ClientCache
    from pytgcalls.pytgcalls_session import PyTgCallsSession
    from pyrogram.session import Session
    assert callable(PyTgCalls._handle_connection_changed) and Session.START_TIMEOUT
    assert PyTgCallsSession.notice_displayed is False
    cache = ClientCache(60, SimpleNamespace(no_updates=lambda: False))
    assert hasattr(cache._call_participants_cache, 'pop')


def test_the_session_waits_for_the_previous_worker(tmp_path):
    with worker.session_lease(SETTINGS, tmp_path):
        with pytest.raises(worker.SessionLeaseBusy):
            with worker.session_lease(SETTINGS, tmp_path):
                pass
    held = os.open(next(tmp_path.glob('*.lock')), os.O_RDWR)
    fcntl.flock(held, fcntl.LOCK_EX)
    import threading
    threading.Timer(.7, os.close, (held,)).start()
    with worker.session_lease(SETTINGS, tmp_path, wait=5):
        pass


def test_the_controller_adopts_a_call_that_a_play_command_rejoined(tmp_path):
    driver = VoiceProcessDriver(SETTINGS, tmp_path)
    driver.proc = SimpleNamespace(returncode=None, pid=1)
    driver._connected, driver._generation = True, 1

    async def join(chat_id):
        raise AssertionError('joined twice')
    driver.join = join

    async def query(*args, **kwargs):
        return {'mode': 'manual', 'updated_at': 1}
    voice = VoiceController(SimpleNamespace(db=SimpleNamespace(query=query), music=None, screen=None),
                            SETTINGS, driver)
    asyncio.run(voice.step())
    assert voice.connected and voice.state == 'connected'
