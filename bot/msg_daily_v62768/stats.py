"""Read the already-existing GC daily journal. Never infer missing history."""
from __future__ import annotations
from datetime import datetime, timezone
from dataclasses import dataclass
from zoneinfo import ZoneInfo

TZ=ZoneInfo('America/Bahia')

@dataclass(frozen=True)
class DailySnapshot:
    chat_id:int
    observed:int|None
    date_key:str
    end_local:datetime
    first_observed:int|None
    coverage_note:str

async def read_snapshot(counter, chat_id:int, at:datetime) -> DailySnapshot:
    """A read-only snapshot of the same per-user/day aggregates used by /gc.

    The GC counter uses exactly-once (chat_id,message_id) inserts transactionally.
    Queries are serialized with its existing lock to avoid reading halfway through
    a write. The timestamp is captured ONCE before I/O to handle day boundaries.
    """
    if at.tzinfo is None:
        raise ValueError('A timezone-aware timestamp is required')
    from ..gc.store import group_timezone
    if getattr(group_timezone(),'key',None)!='America/Bahia':
        raise RuntimeError('GC_TIMEZONE incompatible: expected America/Bahia')
    local=at.astimezone(TZ)
    day=local.date().isoformat()
    chat_id=int(chat_id)
    async with counter.lock:
        if counter.conn is None:
            raise RuntimeError('GC database unavailable')
        async with counter.conn.execute(
            'SELECT COALESCE(SUM(messages),0),COUNT(*) FROM gc_daily '
            'WHERE chat_id=? AND day=?', (chat_id,day)) as c:
            total,rows=await c.fetchone()
        async with counter.conn.execute(
            'SELECT started_at FROM gc_activation WHERE chat_id=?', (chat_id,)) as c:
            a=await c.fetchone()
        async with counter.conn.execute(
            'SELECT MIN(first_at),MAX(last_at) FROM gc_users WHERE chat_id=?',
            (chat_id,)) as c:
            first,last=await c.fetchone()
    # 0 is a truthful *observed* count if the tracker has an activation record;
    # but with no evidence of observation, 'unknown' is not silently rendered 0.
    ever_tracked=(a is not None or first is not None or int(rows)>0)
    first_seen=int(a[0]) if a is not None else (int(first) if first is not None else None)
    if not ever_tracked:
        count=None
        note='Atualizado hoje · Sem histórico verificado'
    else:
        count=max(0,int(total))
        # Even an older activation time does not prove uninterrupted observation.
        # This is a precise total of OBSERVED messages, never a full chat claim.
        note='Atualizado hoje · Mensagens observadas'
    return DailySnapshot(chat_id,count,day,local,first_seen,note)
