"""Owner-only /clear, event-loop lag median and P95 with safe cleanup adapter."""
from __future__ import annotations
import asyncio
import logging
import math
import shutil
import statistics
import time
from .behanc_maintenance_v3 import media_active, shared_guard, cleanup_compatible

LOG = logging.getLogger('media_guard.behanc_clear_v3')
SAMPLES = 32
INTERVAL = 0.020
SETTLE = 0.150


async def loop_lag_stats(*, samples=SAMPLES, interval=INTERVAL,
                         sleep=asyncio.sleep, clock=time.perf_counter):
    if not (10 <= samples <= 100) or not (0.005 <= interval <= 0.05):
        raise ValueError('Unsafe event loop sample configuration')
    delays = []
    started = clock()
    for _ in range(samples):
        before = clock()
        await sleep(interval)
        delays.append(max(0.0, clock() - before - interval) * 1000.0)
    values = sorted(delays)
    return dict(samples=len(values), median_ms=round(statistics.median(values), 2),
                p95_ms=round(values[math.ceil(0.95 * len(values)) - 1], 2),
                maximum_ms=round(values[-1], 2),
                window_ms=round((clock() - started) * 1000.0, 2))


async def perform(service, *, dry_run=False, progress=None):
    if media_active(service):
        return {'busy': True}
    before = await loop_lag_stats()
    root = service.config.data_dir
    free_before = await asyncio.to_thread(lambda: shutil.disk_usage(root).free)
    if progress:
        await progress(25)
    if media_active(service):
        return {'busy': True}
    outcome = await asyncio.to_thread(cleanup_compatible, root, dry_run=dry_run)
    if progress:
        await progress(75)
    free_after = await asyncio.to_thread(lambda: shutil.disk_usage(root).free)
    await asyncio.sleep(SETTLE)
    after = await loop_lag_stats()
    if progress:
        await progress(100)
    return dict(busy=False, before=before, after=after,
                disk_delta_bytes=free_after - free_before, **outcome)


def format_report(result):
    if result['busy']:
        return 'Limpeza adiada: existem tarefas de mídia ativas.'
    a, b = result['before'], result['after']
    label = 'Candidatos' if result['dry_run'] else 'Temporários removidos'
    total = result['candidates'] if result['dry_run'] else result['deleted']
    lines = [f'{label}: {total}',
             f'Bytes varridos/liberados: {result["bytes_freed"]/1024:.1f} KB',
             f'Espaço livre (diferença): {result["disk_delta_bytes"]/1024:+.1f} KB',
             f'Lag antes (mediana/P95; {a["samples"]} amostras): {a["median_ms"]:.2f} / {a["p95_ms"]:.2f} ms',
             f'Lag depois (mediana/P95; {b["samples"]} amostras): {b["median_ms"]:.2f} / {b["p95_ms"]:.2f} ms',
             f'Variação da mediana: {b["median_ms"]-a["median_ms"]:+.2f} ms']
    if result.get('unsupported_dry_run'):
        lines.append('O limpador atual não suporta dry-run: nenhuma exclusão executada.')
    if result['failed']:
        lines.append(f'Falhas individuais: {result["failed"]}')
    if not result['dry_run'] and not result['deleted']:
        lines.append('Nenhum temporário elegível foi removido.')
    lines.append('Amostragem pontual; lag do loop não é ping do Telegram nem prova regressão.')
    return '\n'.join(lines)


async def command(service, update, context, owner_id):
    user = getattr(update, 'effective_user', None)
    chat = getattr(update, 'effective_chat', None)
    msg = getattr(update, 'effective_message', None)
    if not user or int(user.id) != int(owner_id) or not chat or not msg:
        return
    if chat.type != 'private':
        cfg = await service.db.group(chat.id)
        if not cfg or not cfg['active']:
            return
    args = getattr(context, 'args', None) or []
    if len(args) > 1 or (args and args[0].lower() not in ('dry-run', 'dryrun')):
        await msg.reply_text('Uso: /clear ou /clear dry-run', do_quote=False)
        return
    dry_run = bool(args)
    guard = shared_guard(service)
    if guard.locked() or time.monotonic() < service._behanc_clear_v3_cooldown:
        await msg.reply_text('Limpeza em execução ou cooldown ativo.', do_quote=False)
        return
    async with guard:
        if media_active(service):
            await msg.reply_text('Limpeza adiada: mídia em execução.', do_quote=False)
            return
        panel = await msg.reply_text('Analisando temporários · 0%', do_quote=False)
        last = 0
        async def progress(pct):
            nonlocal last
            if pct <= last:
                return
            last = pct
            try:
                await panel.edit_text(f'Analisando temporários · {pct}%')
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.debug('Progress panel edit failed: %s', type(exc).__name__)
        try:
            result = await perform(service, dry_run=dry_run, progress=progress)
            report = format_report(result)
            try:
                await panel.edit_text(report)
            except asyncio.CancelledError:
                raise
            except Exception:
                await msg.reply_text(report, do_quote=False)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('Failed to run /clear')
            try:
                await panel.edit_text('Falha no /clear; consulte os logs locais.')
            except Exception:
                LOG.warning('Unable to display /clear error')
        finally:
            service._behanc_clear_v3_cooldown = time.monotonic() + (0 if dry_run else 90)
