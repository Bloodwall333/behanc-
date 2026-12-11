"""Offline regression: call ownership, progressive MP4 and party commands."""
from __future__ import annotations
import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.call_ownership import CallOwnership, CallBusy
from bot.call_media import ffmpeg_commands
from bot.party import Party
from bot.progressive import has_faststart_mp4, ProgressiveSession, ProgressiveUnavailable, local_progressive
from bot.progressive_probe import choose_format
from bot.voice_worker_p3 import NativeEngine
from bot.link_media import LinkMedia


@pytest.mark.asyncio
async def test_ownership_rejects_mixed_media_even_if_started_concurrently():
    lease = CallOwnership()
    events = await asyncio.gather(lease.claim('screen'), lease.claim('music'), return_exceptions=True)
    assert sum(isinstance(x, CallBusy) for x in events) == 1
    assert lease.owner in ('screen','music')
    assert not await lease.release('music' if lease.owner == 'screen' else 'screen')
    assert await lease.release(lease.owner)
    assert lease.owner is None


@pytest.mark.asyncio
async def test_generation_guards_stale_stream_cleanup():
    lease = CallOwnership()
    first = await lease.claim('screen')
    assert await lease.release('screen', first)
    second = await lease.claim('music')
    assert second > first
    assert not await lease.release('screen', first)
    assert lease.owner == 'music'


@pytest.mark.asyncio
async def test_duplicate_join_cannot_replace_playing_video():
    engine = NativeEngine.__new__(NativeEngine)
    engine.cfg = SimpleNamespace(chat_id=-123)
    engine.connected = True
    engine.profile = {'kind':'play_video'}
    class Fake:
        async def play(self, *_):
            pytest.fail('join must never replay the silent source')
    engine.calls = Fake()
    result = await engine.execute({'op':'join','chat_id':-123})
    assert result == {'kind':'play_video'}
    result = await engine.execute({'op':'silence','chat_id':-123}) if False else result
    assert engine.connected


@pytest.mark.asyncio
async def test_silence_when_disconnected_does_not_rejoin():
    engine = NativeEngine.__new__(NativeEngine)
    engine.cfg = SimpleNamespace(chat_id=-123)
    engine.connected = False
    engine.profile = {}
    engine.calls = None
    assert await engine.execute({'op':'silence','chat_id':-123}) == {}


def atom(tag, data):
    return (len(data)+8).to_bytes(4,'big')+tag+data


def test_moov_before_mdat_only(tmp_path):
    fast = tmp_path/'fast.mp4'
    slow = tmp_path/'slow.mp4'
    ftyp=atom(b'ftyp', b'isom'+bytes(12))
    moov=atom(b'moov',bytes(32))
    mdat=atom(b'mdat',bytes(64))
    fast.write_bytes(ftyp+moov+mdat)
    slow.write_bytes(ftyp+mdat+moov)
    assert has_faststart_mp4(fast)
    assert not has_faststart_mp4(slow)
    assert not has_faststart_mp4(tmp_path/'absent.mp4')


def test_incomplete_mp4_does_not_start(tmp_path):
    path=tmp_path/'part.mp4'
    path.write_bytes(atom(b'ftyp',b'isom')+(5000).to_bytes(4,'big')+b'moov')
    assert not has_faststart_mp4(path)


def test_format_selection_requires_single_mp4_audio_and_video():
    info={'title':'Movie', 'duration':3600, 'formats':[
        {'ext':'mp4','acodec':'none','vcodec':'avc1', 'url':'https://example.com/video', 'height':720,'protocol':'https'},
        {'ext':'mp4','acodec':'mp4a','vcodec':'avc1','url':'https://example.com/360', 'height':360,'fps':30,'protocol':'https'},
        {'ext':'mp4','acodec':'mp4a','vcodec':'avc1','url':'https://example.com/720', 'height':720,'fps':30,'protocol':'https'},
        {'ext':'mp4','acodec':'mp4a','vcodec':'avc1','url':'http://192.168.0.1/private', 'height':720,'fps':30,'protocol':'http'}]}
    assert choose_format(info,max_bytes=2**30,min_height=720)['height']==720
    assert choose_format(info,max_bytes=2**30,min_height=360)['height']==720
    assert choose_format({'formats':[info['formats'][1]]},max_bytes=2**30,min_height=720) is None


def test_direct_ffmpeg_network_remains_forbidden_but_local_stream_is_supported():
    args = dict(dimensions=(1280,720,30),duration=120)
    audio,video=ffmpeg_commands(Path('/tmp/movie.mp4'),**args)
    assert "-protocol_whitelist file,pipe " in audio
    assert 'http,tcp' not in audio
    audio2,video2=ffmpeg_commands('http://127.0.0.1:1234/'+'a'*48,**args)
    assert 'file,pipe,http,tcp' in audio2
    assert '-seekable 0' in video2


def test_progressive_local_token_requires_private_manifest(tmp_path):
    root=tmp_path
    folder=root/'screen_test'
    folder.mkdir()
    token='a'*48
    file=folder/'progressive.mp4'
    file.write_bytes(b'ftyp_fake_data')
    access=root/'progressive_access';access.mkdir()
    value='http://127.0.0.1:1234/'+token
    marker=access/(token+'.json')
    marker.write_text(json.dumps({'url':value,'file':str(file),'created':time.time()}))
    marker.chmod(0o600)
    assert local_progressive(value,root)[1]==file
    with pytest.raises(ValueError): local_progressive('https://example.com/abcdef',root)
    with pytest.raises(ValueError): local_progressive('http://127.0.0.2:1234/'+token,root)
    marker.chmod(0o644)
    with pytest.raises(ValueError): local_progressive(value,root)


@pytest.mark.asyncio
async def test_loopback_server_streams_initial_bytes_and_future_chunks(tmp_path):
    root=tmp_path
    folder=root/'screen_fake';folder.mkdir()
    session=ProgressiveSession(root,folder,{'url':'https://example.com/video.mp4','title':'Test',
                 'duration':5,'size':0},max_bytes=40*1024*1024)
    a=atom(b'ftyp',b'isom'+bytes(8))+atom(b'moov',bytes(24))
    b=atom(b'mdat',bytes(128))
    async def fake_download():
        session.file.write_bytes(a)
        async with session._cond:
            session.size=len(a)
            session._cond.notify_all()
        await asyncio.sleep(.08)
        with session.file.open('ab') as stream:
            stream.write(b);stream.flush()
        async with session._cond:
            session.size+=len(b);session.finished=True
            session._cond.notify_all()
    session._download=fake_download
    try:
        await session.start()
        await session.wait_ready(minimum_bytes=10, timeout=2)
        from urllib.parse import urlsplit
        parts=urlsplit(session.url)
        reader,writer=await asyncio.open_connection('127.0.0.1',parts.port)
        writer.write(f'GET {parts.path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n'.encode())
        await writer.drain()
        response=await asyncio.wait_for(reader.read(),2)
        assert b'HTTP/1.1 200 OK' in response
        assert a in response and b in response
        writer.close();await writer.wait_closed()
    finally:
        await session.close()
    assert not session._manifest.exists()


@pytest.mark.asyncio
async def test_party_vote_skip_distinct_users_and_once_per_item():
    owner=CallOwnership()
    await owner.claim('music')
    class Music:
        current = object()
        queue = []
        times = 0
        async def skip(self): self.times += 1
    music=Music()
    svc=SimpleNamespace(call_owner=owner,music=music)
    party=Party(svc)
    assert '1/3' in await party.vote_skip(10)
    assert '1/3' in await party.vote_skip(10)
    assert '2/3' in await party.vote_skip(20)
    assert 'ACCEPTED' in await party.vote_skip(30)
    assert music.times == 1
    assert 'ALREADY' in await party.vote_skip(40)
    music.current=object()
    assert '1/3' in await party.vote_skip(40)


def test_party_choices_and_moods_reject_spam():
    party=Party(SimpleNamespace(call_owner=None,voice=None,music=None,screen=None))
    assert party.pick('Cinema | Jazz') in ('PARTY | RANDOM PICK\nCinema','PARTY | RANDOM PICK\nJazz')
    with pytest.raises(ValueError): party.pick('same | same')
    with pytest.raises(ValueError): party.pick('x'*500+' | y')
    assert 'FOCUS' in party.mood('focus')
    assert 'CHALLENGE' in party.challenge()


def test_screen_maximum_four_hours_and_r2_gallery_untouched(monkeypatch,tmp_path):
    monkeypatch.delenv('SCREEN_MAX_MINUTES',raising=False)
    monkeypatch.delenv('SCREEN_MAX_MB',raising=False)
    obj=LinkMedia(SimpleNamespace(config=SimpleNamespace(data_dir=tmp_path)),mode='screen')
    assert obj.max_seconds==240*60
    assert obj.max_bytes==768*1024*1024
    import hashlib
    gallery=Path(__file__).resolve().parents[1]/'bot'/'link_gallery.py'
    assert hashlib.sha256(gallery.read_bytes()).hexdigest() == '6e8958eb6064c67bb3b6fc59e371a1447fffef72b741b341f5775a274c6b798f'
