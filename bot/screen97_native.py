"""MG97: bounded Telegram-side publication check for the outgoing video track.

A successful native play() is not evidence that a group member can view video.
Only a matching *self participant* with a non-paused video/presentation is
positive evidence that Telegram advertises the outgoing track. Not frames/quality.
The implementation is optional on older Pyrogram forks and fails open diagnostically.
"""
import asyncio
import logging
import os

LOG = logging.getLogger('media_guard.screen97.native')


def _video_evidence(participant, device):
    if device not in ('screen', 'camera'):
        return {'supported': False, 'detail': 'unknown_device'}
    track = getattr(participant, 'presentation' if device == 'screen' else 'video', None)
    if track is None:
        # Some client versions may advertise the stream in the other slot.
        # Never restart a potentially visible video on such ambiguous data.
        other = getattr(participant, 'video' if device == 'screen' else 'presentation', None)
        if other is not None and not bool(getattr(other, 'paused', False)):
            return {'supported': False, 'detail': 'alternate_video_track_present'}
        return {'supported': True, 'advertised': False, 'detail': 'track_absent'}
    if bool(getattr(track, 'paused', False)):
        return {'supported': True, 'advertised': False, 'detail': 'track_paused'}
    return {'supported': True, 'advertised': True, 'detail': 'track_advertised'}


def _is_self(participant, user_id):
    if getattr(participant, 'is_self', False) is True or getattr(participant, 'self', False) is True:
        return True
    peer = getattr(participant, 'peer', None)
    return user_id is not None and (getattr(peer, 'user_id', None) == user_id)


async def probe(engine):
    """Read MTProto participant state once; bounded, never mutates the call."""
    if not engine.connected or engine.client is None or not engine.calls:
        return {'supported': False, 'detail': 'call_not_connected'}
    if engine.profile.get('kind') != 'play_video':
        return {'supported': False, 'detail': 'not_playing_video'}
    device = engine.profile.get('video_device')
    if device not in ('screen', 'camera'):
        return {'supported': False, 'detail': 'video_device_unknown'}
    try:
        from pyrogram.raw.functions.phone import GetGroupParticipants
        from pyrogram.raw.types import InputPeerSelf
        get_input = engine.calls._app.get_input_call
        call = await asyncio.wait_for(get_input(engine.cfg.chat_id), timeout=4)
        if call is None:
            return {'supported': False, 'detail': 'input_call_missing'}
        method = GetGroupParticipants(call=call, ids=[InputPeerSelf()], sources=[], offset='', limit=10)
        response = await asyncio.wait_for(engine.client.invoke(method), timeout=5)
        me = getattr(getattr(engine.client, 'me', None), 'id', None)
        person = next((p for p in getattr(response, 'participants', []) if _is_self(p, me)), None)
        if person is None:
            return {'supported': False, 'detail': 'self_participant_missing'}
        return {'device': device, **_video_evidence(person, device)}
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # A failed probe must never kill a healthy stream or trigger a restart.
        LOG.debug('MG97 probe unavailable | type=%s', type(exc).__name__)
        return {'supported': False, 'detail': 'probe_' + type(exc).__name__[:42]}


def install(NativeEngine):
    if getattr(NativeEngine, '_mg97_native_installed', False):
        return
    original = NativeEngine.execute
    original_init = NativeEngine.__init__

    def initialize(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        # /screen is a Telegram screen *presentation*, not a camera tile.
        # Some older setups forced SCREEN_VIDEO_DEVICE=camera as a workaround;
        # in that mode PyTgCalls joins a camera track instead of presentation.
        # Preserve a documented opt-out for clients requiring legacy camera.
        override = os.getenv('MG97_SCREEN_TRACK', 'screen').strip().lower()
        if override not in ('screen', 'camera', 'preserve'):
            override = 'screen'
        if override in ('screen', 'camera'):
            old = self.video_device
            self.video_device = override
            if old != self.video_device:
                LOG.warning('MG97 video route | requested=%s | selected=%s', old, override)

    async def execute(self, request):
        if request.get('op') == 'probe_video':
            if request.get('chat_id') != self.cfg.chat_id:
                raise ValueError('Call ID mismatch')
            return await probe(self)
        return await original(self, request)

    NativeEngine.__init__ = initialize
    NativeEngine.execute = execute
    NativeEngine._mg97_native_installed = True
