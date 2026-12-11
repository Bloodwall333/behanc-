"""Idempotent result delivery by editing the original group invitation.

No extra stakes, no extra message while the group edit outcome is ambiguous.
"""
from __future__ import annotations
import asyncio
import html
import logging
from telegram.error import BadRequest, TelegramError

LOG=logging.getLogger('media_guard.mini_bet.delivery')


def safe(value):
    return html.escape(str(value or 'Participante')[:60])


def format_result(payload):
    return ('<b>BEHANC | RESULTADO</b>\n'
            f'<b>Vitória:</b> {safe(payload["winner"])}\n'
            f'<b>Derrota:</b> {safe(payload["loser"])}\n'
            f'<b>Aposta:</b> {int(payload["stake"])} pontos\n'
            f'<b>Ganho:</b> +{int(payload["points"])} pontos')


def is_missing_message(error):
    msg=str(error).lower()
    return any(part in msg for part in ('message to edit not found','message not found',
                                       'message can\'t be edited','message cannot be edited',
                                       'message_id_invalid','message_id is invalid',
                                       'message identifier is not specified'))


async def publish_result(bot, engine, item):
    import json
    mid=item['id']
    data=json.loads(item['payload'])
    message=format_result(data)
    details=await asyncio.to_thread(engine.delivery_info,mid)
    if not details or details['status']!='finished':
        await asyncio.to_thread(engine.mark_outbox,mid,'uncertain')
        LOG.error('Mini Bet outbox has no matching finished game')
        return
    message_id=details['message_id']
    chat_id=details['chat_id']
    if message_id:
        try:
            await bot.edit_message_text(chat_id=chat_id,message_id=message_id,
                                        text=message,parse_mode='HTML')
        except BadRequest as exc:
            if 'message is not modified' in str(exc).lower():
                pass  # Previous network timeout may have succeeded: editing is idempotent.
            elif is_missing_message(exc):
                # Target definitely unavailable. Send once; if outcome is unknown,
                # mark uncertain rather than risk a duplicate.
                try:
                    await bot.send_message(chat_id,message,parse_mode='HTML',
                                           message_thread_id=details['thread_id'])
                except TelegramError:
                    await asyncio.to_thread(engine.mark_outbox,mid,'uncertain')
                    LOG.warning('Fallback result delivery uncertain; no automatic duplicate')
                    return
            else:
                raise  # transient Telegram error; safe-to-retry edit
    else:
        try:
            await bot.send_message(chat_id,message,parse_mode='HTML',
                                   message_thread_id=details['thread_id'])
        except TelegramError:
            await asyncio.to_thread(engine.mark_outbox,mid,'uncertain')
            LOG.warning('Send-only result delivery uncertain')
            return
    await asyncio.to_thread(engine.mark_outbox,mid,'sent')


async def run_delivery(bot,engine,item):
    try:
        await publish_result(bot,engine,item)
    except asyncio.CancelledError:
        # An edit may already have succeeded. Idempotent edit retry is safe.
        await asyncio.to_thread(engine.defer_outbox,item['id'])
        raise
    except TelegramError as exc:
        LOG.warning('Mini Bet edit deferred; telegram=%s',type(exc).__name__)
        await asyncio.to_thread(engine.defer_outbox,item['id'])
    except Exception:
        LOG.exception('Mini Bet result edit deferred')
        await asyncio.to_thread(engine.defer_outbox,item['id'])
