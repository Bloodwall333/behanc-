"""BEHANC 6.28.77 — bounded Bot API polling bootstrap with RetryAfter support.

No token, sessions, databases, command registration, MTProto, or Telegram SDK
source modifications. Called only from bot.__main__ at polling startup.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import os
import time

from telegram.error import Conflict, Forbidden, InvalidToken, NetworkError, RetryAfter, TimedOut

LOG = logging.getLogger('behanc.core77')


def retry_seconds(error):
    value = getattr(error, 'retry_after', None)
    if isinstance(value, timedelta):
        return max(0.0, value.total_seconds())
    if value is not None:
        try:
            return max(0.0, float(value))
        except (ValueError, TypeError, OverflowError):
            pass
    raise RuntimeError('RetryAfter sem prazo interpretável: não é seguro repetir imediatamente')


async def visible_sleep(delay):
    """Sleep without sending more API requests; periodic operational logs."""
    remaining = max(float(delay), 0.0)
    LOG.warning('CORE77 | Aguardando janela da Bot API: %.1fs', remaining)
    while remaining > 0:
        chunk = min(remaining, 30.0)
        before = time.monotonic()
        await asyncio.sleep(chunk)
        remaining -= max(0.0, time.monotonic() - before)
        if remaining > 0.5:
            LOG.info('CORE77 | Aguardando limite do Telegram: cerca de %.0fs restantes', remaining)


async def start_polling(updater, **kwargs):
    """Start exactly one polling worker; respect 429 and transient network failures.

    PTB may internally wait in bootstrap. We never cancel that sleep simply
    because the visible status timer expires. No drop_pending_updates=True.
    """
    # The queue is preserved unless MEDIAGUARD_DROP_PENDING_UPDATES=1 asks otherwise.
    kwargs['drop_pending_updates'] = bool(kwargs.get('drop_pending_updates', False))
    if kwargs['drop_pending_updates']:
        LOG.warning('CORE77 | fila pendente descartada por configuração explícita')
    # PTB bootstrap automatic retries can repeat calls without an outer
    # observability point. We own the retry and wait for its RetryAfter.
    kwargs['bootstrap_retries'] = 0

    max_attempts = int(os.environ.get('BEHANC_CORE77_ATTEMPTS', '20'))
    max_attempts = min(max(1, max_attempts), 60)
    max_retry_seconds = 3600.0
    LOG.info('CORE77 | iniciando polling | tentativas_max=%d | fila_preservada=%d', max_attempts, int(not kwargs['drop_pending_updates']))
    for attempt in range(1, max_attempts + 1):
        LOG.info('CORE77 | polling bootstrap tentativa=%d/%d', attempt, max_attempts)
        try:
            task = asyncio.create_task(updater.start_polling(**kwargs), name='core77_poll_bootstrap')
            # A periodic status line is NOT an API retry. A server-directed wait
            # inside PTB can legitimately exceed a minute.
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=45.0)
                if not done:
                    LOG.warning('CORE77 | bootstrap em andamento; nenhuma nova tentativa iniciada')
            result = await task
            if not getattr(updater, 'running', False):
                raise RuntimeError('Updater.start_polling retornou sem updater.running')
            LOG.info('CORE77 | POLLING OK | atualização Telegram ativada')
            return result
        except RetryAfter as exc:
            delay = retry_seconds(exc) + 2.0
            if delay > max_retry_seconds:
                LOG.error('CORE77 | RetryAfter longo (%.0fs). Não repetindo antes do prazo.', delay)
                raise
            LOG.warning('CORE77 | Telegram HTTP 429 | retry_after=%.1fs | tentativa=%d', delay, attempt)
        except Conflict:
            # Another copy holds the token right now; cut in again shortly.
            delay = 2.0
            LOG.warning('TAKEOVER | conflict at bootstrap | retrying in %.0fs | attempt=%d', delay, attempt)
        except (Forbidden, InvalidToken):
            LOG.exception('CORE77 | falha permanente de credencial/permissão ou conflito de polling; sem retry')
            raise
        except (TimedOut, NetworkError) as exc:
            delay = min(90.0, 5.0 * (2 ** (attempt - 1)))
            LOG.warning('CORE77 | falha de rede: %s | espera=%.0fs', type(exc).__name__, delay)
        if attempt == max_attempts:
            raise RuntimeError('CORE77 | polling indisponível após tentativas controladas; não trocamos o token automaticamente')
        await visible_sleep(delay)
