"""Exclusive high-priority /w route; does not touch other Media Guard commands.

The existing /w handler is preserved as a fallback registration, but it will not
receive a /w update handled here because ApplicationHandlerStop is raised.
"""
from __future__ import annotations
from ..profile_photos_v62842 import ranking_photos as ranking_photos42  # MG42_INTEGRITY
from ..incident_core_v62842 import GROUP as INTEGRITY_GROUP42

import asyncio
from io import BytesIO
import logging
import time

from telegram import InputFile
from telegram.error import NetworkError, TimedOut, RetryAfter, TelegramError
from telegram.ext import ApplicationHandlerStop, CommandHandler

from .ranking_manager import get_top_users
from .w_blackglass_v62726 import generate_w_card, VERSION
from .w_blackglass_v62726 import BG as _RANK_BG, HERO as _RANK_HERO
from ..perf_refinement_v62765 import RANKING_CACHE, flag as _mg65_flag

LOG = logging.getLogger('media_guard.xp.blackglass26')
ROUTE = 'W_BLACKGLASS_ROUTE_v62726'
PRIORITY_GROUP = -30000


async def _deliver(controller,update,context):
        # RANK44_REFERENCE_GLASS: existing routing, immutable reference plate.
        from ..rankings_glass_v62844.integration import top10
        return await top10(controller,update,context)


async def handle_w(controller, update, context):
    """Never allow the legacy /w handler to run in later PTB groups."""
    try:
        await _deliver(controller, update, context)
    except (TimedOut, NetworkError) as exc:
        # Telegram has no send_photo idempotency key: retrying after timeout
        # can duplicate a message that the server already accepted.
        LOG.warning('%s | SEND_NETWORK_UNCERTAIN | %s | no_blind_retry',
                    ROUTE, type(exc).__name__)
    except RetryAfter as exc:
        LOG.warning('%s | RATE_LIMIT | %s', ROUTE, type(exc).__name__)
    except TelegramError as exc:
        LOG.warning('%s | TELEGRAM_ERROR | %s', ROUTE, type(exc).__name__)
    except Exception:
        LOG.exception('%s | FAILURE', ROUTE)
    raise ApplicationHandlerStop()


def install_priority_w_v62726(controller, application):
    """Route /w before ordinary group-0 handlers, including older ranking mods."""
    if getattr(controller, '_w_blackglass_route_v62726_installed', False):
        return

    async def callback(update, context):
        return await handle_w(controller, update, context)

    # PTB processes groups in ascending numeric order and only the first
    # matching handler in each group. Choose a group strictly earlier than any
    # existing handler, without deleting or replacing other registrations.
    priority = min(PRIORITY_GROUP, min(application.handlers, default=PRIORITY_GROUP) - 1)
    application.add_handler(CommandHandler('w', callback), group=priority)
    controller._w_blackglass_route_v62726_installed = True
    other_routes = []
    for group, handlers in application.handlers.items():
        for handler in handlers:
            if isinstance(handler, CommandHandler) and 'w' in getattr(handler, 'commands', set()):
                other_routes.append(str(group))
    LOG.info('%s | REGISTERED | group=%s | renderer=%s | detected_w_groups=%s',
                ROUTE, priority, VERSION, ','.join(other_routes))
