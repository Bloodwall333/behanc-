"""BEHANC: remove BOTH photo and poll when a newer quiz replaces them.

Runs only after a new quiz's publication_state was committed successfully.
The ordinary /delc photo guard remains unchanged for quizzes not replaced.
"""
from __future__ import annotations
import asyncio
import logging
import time

LOG = logging.getLogger('media_guard.quiz_replacement_v62760')


def _revoke_old_guard(guard, chat_id, old_ids):
    if not old_ids:
        return []
    params = tuple(int(x) for x in old_ids)
    marks = ','.join('?' for _ in params)
    with guard._db() as db:
        rows = db.execute(
            f'''SELECT photo_message_id,poll_message_id FROM quiz_photo_guard
                 WHERE chat_id=? AND (photo_message_id IN ({marks})
                 OR poll_message_id IN ({marks}))''',
            (int(chat_id), *params, *params)).fetchall()
        db.execute(
            f'''UPDATE quiz_photo_guard SET state='replaced',protected_until=0
                 WHERE chat_id=? AND (photo_message_id IN ({marks})
                 OR poll_message_id IN ({marks}))''',
            (int(chat_id), *params, *params))
    return [int(poll_mid) for _, poll_mid in rows if poll_mid is not None and int(poll_mid) in params]


def schedule_replacement_cleanup(service, chat_id, old_ids):
    """Start cleanup only AFTER publication commit, without awaiting network.

    This is intentional: Automation.publish has a rollback-on-exception block.
    Waiting for Telegram deletes inside Publications.commit could cause a
    cancellation to roll back an already committed *new* quiz.
    """
    mids=list(dict.fromkeys(int(mid) for mid in old_ids if mid is not None))
    if not mids:
        return
    running=getattr(service,'quiz_replacement_tasks_v62760',None)
    if running is None:
        running=set()
        setattr(service,'quiz_replacement_tasks_v62760',running)
    task=asyncio.create_task(remove_replaced_quiz(service,chat_id,mids))
    running.add(task)
    def finished(completed):
        running.discard(completed)
        if not completed.cancelled():
            error=completed.exception()
            if error is not None:
                LOG.error('Quiz replacement task failed; existing pending queue remains',
                          exc_info=(type(error),error,error.__traceback__))
    task.add_done_callback(finished)


async def remove_replaced_quiz(service, chat_id, old_ids):
    """Best-effort immediate deletion, ordinary pending queue handles failures.

    This is invoked while Automation.publish holds the per-chat lock. Never
    call Moderation.delete_one here: that method takes the same lock.
    """
    mids = list(dict.fromkeys(int(mid) for mid in old_ids if mid is not None))
    if not mids:
        return
    guard = getattr(service, 'quiz_photo_guard_v62759', None)
    previous_polls=[]
    if guard is not None:
        try:
            previous_polls = await asyncio.to_thread(_revoke_old_guard, guard, chat_id, mids)
        except Exception:
            # A failed guard update cannot be ignored; keep protected photo
            # and let normal cleanup operate when its original poll ends.
            LOG.exception('Could not release replaced quiz image protection')
            return
    # Publication commit already queued old IDs; some photos have a delayed
    # due_at from /delc. Set only this pair back to due now for retry safety.
    now = time.time()
    for mid in mids:
        await service.db.execute(
            'UPDATE pending SET due_at=?,next_attempt=0 WHERE chat_id=? AND message_id=?',
            (now, int(chat_id), mid))
    # stop_poll makes completion explicit even if the deletion succeeds later.
    for poll_mid in previous_polls:
        try:
            await service.bot.stop_poll(chat_id=chat_id, message_id=poll_mid)
        except Exception as exc:
            LOG.info('Old quiz poll stop unavailable | chat=%s poll=%s reason=%s',
                     chat_id,poll_mid,type(exc).__name__)
    # Deleting old messages is safe only *after* the new publication succeeded.
    # Failures retain the queue entries for the ordinary cleanup worker.
    for mid in mids:
        try:
            await service.bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception as exc:
            description = str(exc).lower()
            if 'message to delete not found' in description or 'message not found' in description:
                row = await service.db.query(
                    'SELECT * FROM pending WHERE chat_id=? AND message_id=?',
                    (int(chat_id),mid),one=True)
                if row:
                    await service.db.finish(row,'missing')
            else:
                LOG.warning('Old quiz removal queued for retry | chat=%s id=%s reason=%s',
                            chat_id, mid, type(exc).__name__)
        else:
            row = await service.db.query(
                'SELECT * FROM pending WHERE chat_id=? AND message_id=?',
                (int(chat_id),mid),one=True)
            if row:
                await service.db.finish(row,'deleted')
    LOG.info('Quiz replaced | chat=%s previous_items=%s',chat_id,len(mids))
