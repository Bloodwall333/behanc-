"""BEHANC call reconciliation v6.28.32.

Do not change any video/audio encoder parameters or defeat worker restart/flood budgets.
In particular, a live audio/video stream never gets recycled for a status probe.
"""
from __future__ import annotations

import asyncio
import logging

LOG = logging.getLogger('media_guard.voice.truth')


def initialize(controller):
    controller._v32_generation = None
    controller._v32_verified_until = 0.0
    controller._v32_next_probe = 0.0
    controller._v32_force_join = False
    controller._v32_manual_at = -1.0e10
    controller._v32_last_presence = 'not_checked'
    controller._v32_last_probe_at = 0.0
    controller._v32_miss_count = 0
    controller._v32_unknown_recycle_at = -1.0e10


def manual_request(controller, value):
    if value == 'manual':
        controller._v32_force_join = True
        controller._v32_next_probe = 0.0


def _diag(driver):
    if driver is None:
        return {}
    try:
        return driver.diagnostics() if hasattr(driver, 'diagnostics') else {}
    except (OSError, RuntimeError, TypeError):
        return {}


def worker_retry(controller):
    return max(0, int(_diag(controller.driver).get('retry_in') or 0))

def _media_busy(controller):
    # The worker's `_media_kind` can remain stale after EOF or a native crash.
    # Use service ownership to protect actual live /play and /screen streams.
    screen = getattr(controller.s, 'screen', None)
    music = getattr(controller.s, 'music', None)
    owner = getattr(controller.s, 'call_owner', None)
    return bool((screen is not None and getattr(screen, 'busy', False)) or
                (music is not None and getattr(music, 'current', None)) or
                (owner is not None and getattr(owner, 'owner', None) is not None))


def _set_stale(controller, now, reason, *, honour_cooldown=True):
    controller.connected = False
    controller.state = 'reconnecting'
    controller.error = reason[:90]
    controller._v32_verified_until = 0
    controller._v32_last_presence = reason
    controller._v32_next_probe = now + 12
    try:
        controller._idle_verifier.reset(now)
    except (AttributeError, TypeError):
        pass
    budget = float(_diag(controller.driver).get('retry_in') or 0)
    controller.resume_at = max(now + budget, controller.flood_until,
                               controller.resume_at if honour_cooldown else now)


def reconcile_generation(controller, now):
    """Catch a restarted/dead child even when parent's connected flag is true."""
    drv = controller.driver
    if drv is None or not controller.connected:
        return
    if not hasattr(drv, 'diagnostics'):
        # Non-isolated test drivers should not be considered crashed.
        return
    d = _diag(drv)
    gen = d.get('generation')
    if controller._v32_generation is None:
        controller._v32_generation = gen
    if not d.get('alive', True):
        _set_stale(controller, now, 'worker_exited', honour_cooldown=False)
    elif gen != controller._v32_generation:
        _set_stale(controller, now, 'worker_generation_changed', honour_cooldown=False)
        controller._v32_generation = gen
    elif not d.get('connected', True):
        _set_stale(controller, now, 'worker_disconnected', honour_cooldown=False)
    elif d.get('last_heartbeat_age') is not None and d['last_heartbeat_age'] > 125:
        # Avoid declaring a live track dead due to a short, busy MTProto response.
        controller._v32_verified_until = 0
        controller._v32_last_presence = 'heartbeat_expired'
        controller.state = 'verifying'


async def reconcile_presence(controller, now, mode):
    """Conservative proof of membership while idle; manual /call join can rejoin.

    Missing presence is definite when native registry or Telegram participant
    query says absent; unsupported/transient errors never count as definite.
    """
    if mode not in ('manual','auto') or not controller.connected:
        return
    driver = controller.driver
    if driver is None or not hasattr(driver, 'presence'):
        return
    if _media_busy(controller):
        return
    forced = controller._v32_force_join
    if forced and now - controller._v32_manual_at < 20:
        controller._v32_force_join = False
        return
    if not forced and now < controller._v32_next_probe:
        return
    # _request_lock protects concurrent /play, /screen RPCs from idle probing.
    if getattr(getattr(driver, '_request_lock', None), 'locked', lambda: False)():
        return
    controller._v32_next_probe = now + 45
    controller._v32_force_join = False
    if forced:
        controller._v32_manual_at = now
    try:
        result = await driver.presence(controller.cfg.chat_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        controller._v32_last_presence = 'probe_error_' + type(exc).__name__
        LOG.warning('Voice presence inconclusive | error=%s', type(exc).__name__)
        return
    if not isinstance(result, dict):
        controller._v32_last_presence = 'probe_unsupported'
        return
    controller._v32_last_probe_at = now
    joined = result.get('joined')
    controller._v32_last_presence = str(result.get('detail') or 'presence')[:70]
    if joined is True:
        controller._v32_verified_until = now + 65
        controller._v32_miss_count = 0
        controller.error = ''
        return
    if joined is None:
        # No automatic action on an inconclusive result. An operator's explicit
        # /call join is different: on an idle bot, permit ONE controlled reset
        # even when the server cannot verify the cached participant. This makes
        # /call join functional with PyTgCalls forks lacking participant probes.
        if (forced and now-controller._v32_unknown_recycle_at >= 120
                and now >= controller.flood_until
                and not float(_diag(driver).get('retry_in') or 0)
                and hasattr(driver, 'recycle_idle')):
            controller._v32_unknown_recycle_at = now
            # Forced/manual recovery only; active media ownership was already
            # excluded before probing. The native media kind can be stale.
            if hasattr(driver, '_media_kind'):
                driver._media_kind = ''
            try:
                restarted = await driver.recycle_idle('mg32_manual_unverified')
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning('Explicit voice rejoin deferred | error=%s',type(exc).__name__)
                return
            if restarted:
                _set_stale(controller,now,'manual_reconnect_unverified',honour_cooldown=False)
                controller._v32_generation=_diag(driver).get('generation')
        return
    # Server- or native-confirmed absence: recycle *idle only*, honoring budget.
    controller._v32_miss_count += 1
    if not forced and controller._v32_miss_count < 2:
        # Two misses prevent a transient observer race from restarting the call.
        controller._v32_next_probe = now + 8
        controller.state = 'verifying'
        controller._v32_verified_until = 0
        return
    reason = controller._v32_last_presence
    budget = float(_diag(driver).get('retry_in') or 0)
    if budget or now < controller.flood_until:
        _set_stale(controller, now, reason, honour_cooldown=False)
        return
    if hasattr(driver, 'recycle_idle'):
        # A provably absent call cannot be sending audio/video. Drop only the
        # stale media-kind flag so the existing idle-only recycle may proceed.
        if hasattr(driver, '_media_kind'):
            driver._media_kind = ''
        try:
            recycled = await driver.recycle_idle('mg32_' + reason[:48])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('Voice idle recycle deferred | error=%s', type(exc).__name__)
            controller._v32_next_probe = now + 20
            return
        if not recycled:
            controller._v32_next_probe = now + 15
            return
    _set_stale(controller, now, reason, honour_cooldown=False)
    controller._v32_generation = _diag(driver).get('generation')
    controller._v32_miss_count = 0
    # A human explicitly requested /call join. The usual 45s spacing remains
    # except when the previous attempt is already outside its normal window.
    LOG.warning('Voice presence lost; rejoin queued | reason=%s', reason)


def mark_join(controller, now):
    controller._v32_generation = _diag(controller.driver).get('generation')
    controller._v32_verified_until = 0
    controller._v32_next_probe = now + 3
    controller._v32_last_presence = 'join_accepted_waiting_verification'
    controller._v32_miss_count = 0
    controller._v32_force_join = False


def status_line(controller):
    now = controller.clock()
    d = _diag(controller.driver)
    local_ok = bool(controller.connected and
                    (not d or (d.get('alive') and d.get('connected') and
                     (controller._v32_generation is None or
                      d.get('generation') == controller._v32_generation))))
    verified = bool(local_ok and controller._v32_verified_until > now)
    if not local_ok:
        actual = 'False'
        state = ('stale' if controller.connected else controller.state).upper()
    elif verified:
        actual = 'True'
        state = controller.state.upper()
    else:
        actual = 'unverified'
        state = 'VERIFYING'
    wait = max(0, int(controller.resume_at-now))
    # Never claim actual Telegram participation just because the worker PID is alive.
    return (f'VOICE | {state} | mode={controller.mode} | connected={actual} | '
            f'retry_in={wait}s | configured={controller.cfg.ready} | '
            f'presence={controller._v32_last_presence}' +
            (f' | error={controller.error[:100]}' if controller.error else '') +
            controller._engine_status())
