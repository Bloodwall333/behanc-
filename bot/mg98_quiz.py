"""BEHANC quiz editorial + visual reforge (additive, preserves v60 DB/contracts)."""
from __future__ import annotations
import json
import logging
import random
import sqlite3
import time
from collections import Counter
from dataclasses import replace
from functools import lru_cache
from pathlib import Path


LOG=logging.getLogger('media_guard.quiz98')
HERE=Path(__file__).resolve().parent


def norm(t):
    return ' '.join(str(t).casefold().split())


def curated_bank(engine, path=None):
    raw=json.loads(Path(path or HERE/'mg98_curated.json').read_text('utf8'))
    if raw.get('schema')!=1: raise ValueError('MG98 curated catalog schema mismatch')
    result=[]; seen=set(); subjects=set(); counts=Counter()
    for row in raw['items']:
        level=row['tier']; subject=str(row['subject']).strip()
        question=str(row['question']).strip()
        options=row['options']; correct=int(row['correct'])
        if not 2<=len(subject)<=60 or not 15<=len(question)<=290 or any(c in question for c in '\x00\x01'):
            raise ValueError('MG98 invalid curated statement')
        if len(options)!=4 or len(set(map(norm,options)))!=4:
            raise ValueError('MG98 ambiguous/repeated alternatives')
        key=(level,norm(question))
        if key in seen: raise ValueError('MG98 duplicate curated question')
        seen.add(key); subjects.add(subject); counts[level]+=1
        result.append(engine.make_question(level,subject,question,options,correct))
    if len(subjects)<24 or min(counts.get(tier,0) for tier in ('easy','medium','hard'))<25:
        raise ValueError('MG98 insufficient curated questions/topics')
    return tuple(result)


def render_ios(q):
    """Visual quiz stimulus (bot.ui.renders.quiz_visual); raises if q has no visual."""
    from .ui.renders import quiz_visual
    return quiz_visual(q.question, q.category, getattr(q, 'difficulty', None), q.visual)


def ensure_shuffle_storage(engine_instance):
    with engine_instance._db() as db:
        db.execute('CREATE TABLE IF NOT EXISTS mg98_option_positions(chat_id INTEGER NOT NULL, question_key TEXT NOT NULL, position INTEGER NOT NULL, at REAL NOT NULL, PRIMARY KEY(chat_id,question_key))')
        db.execute('CREATE INDEX IF NOT EXISTS mg98_positions_time ON mg98_option_positions(chat_id,at)')


def choose_correct_position(engine_instance, chat_id, rng=None):
    rng=rng or random.SystemRandom()
    try:
        with engine_instance._db() as db:
            recent=[int(row[0]) for row in db.execute(
                'SELECT position FROM mg98_option_positions WHERE chat_id=? ORDER BY at DESC LIMIT 40',(int(chat_id),))]
    except sqlite3.Error:
        recent=[]
    counts=Counter(recent)
    # Choose the least-used alternative position; avoid repeating last twice
    # when at least two alternatives remain equally eligible.
    eligible=sorted(range(4),key=lambda i:(counts[i], i in recent[:2]))
    low=min(counts[x] for x in range(4))
    tied=[x for x in eligible if counts[x]==low and x not in recent[:2]]
    if not tied:tied=[x for x in eligible if counts[x]==low]
    return rng.choice(tied)


def shuffle_reserved(q, index, rng=None):
    rng=rng or random.SystemRandom()
    correct=q.options[q.correct]
    wrong=[option for i,option in enumerate(q.options) if i!=q.correct]
    rng.shuffle(wrong)
    wrong.insert(index,correct)
    return replace(q, options=tuple(wrong),correct=index)


def install(service, app=None):
    try:
        from .quiz_expansion_v62757 import engine as old
    except ImportError as exc:
        raise RuntimeError('MG98 SAFE STOP: v6.27.60 quiz engine not installed') from exc
    instance=getattr(service,'quiz_engine_v62757',None)
    if instance is None:raise RuntimeError('MG98 SAFE STOP: quiz engine not initialized')
    if getattr(old.QuizEngine,'_mg98_installed',False):return
    curated=curated_bank(old)
    original=len(instance._pool)
    catalog=dict((q.key,q) for q in instance._pool)
    existing_normalized={(q.tier,norm(q.question)) for q in catalog.values()}
    added=0
    for q in curated:
        if (q.tier,norm(q.question)) not in existing_normalized:
            catalog[q.key]=q;added+=1
    # Do not rewrite or truncate legacy history; stable keys preserve earlier uses.
    instance._pool=tuple(catalog.values())
    instance._by_key={q.key:q for q in instance._pool}
    ensure_shuffle_storage(instance)
    original_reserve=old.QuizEngine.reserve
    original_commit=old.QuizEngine.commit

    def reserve(self, chat_id, *a, **kw):
        item=original_reserve(self,chat_id,*a,**kw)
        position=choose_correct_position(self,chat_id)
        return shuffle_reserved(item,position)

    def commit(self, reserved, poll_id, message_id):
        result=original_commit(self,reserved,poll_id,message_id)
        # The quiz has been published and recorded; a failure to update the
        # soft balancing index must not roll back a live Telegram poll.
        try:
            with self._db() as db:
                db.execute('INSERT OR REPLACE INTO mg98_option_positions(chat_id,question_key,position,at) VALUES(?,?,?,?)',
                           (int(reserved.chat_id),reserved.key,int(reserved.correct),time.time()))
                db.execute('DELETE FROM mg98_option_positions WHERE chat_id=? AND at<?',
                           (int(reserved.chat_id),time.time()-90*86400))
        except sqlite3.Error as exc:
            LOG.warning('MG98 quiz option-index deferred: %s',type(exc).__name__)
        return result
    old.QuizEngine.reserve=reserve
    old.QuizEngine.commit=commit
    old.render_stimulus=render_ios
    old.QuizEngine.render_stimulus=staticmethod(render_ios)
    old.QuizEngine._mg98_installed=True
    if app is not None:
        from telegram.ext import CommandHandler
        async def quizstats(update,context):
            stats=Counter(q.category for q in instance._pool)
            tier=Counter(q.tier for q in instance._pool)
            lines=['BEHANC QUIZ | QUALIDADE',
                   f'Total: {len(instance._pool)} | Matérias: {len(stats)}',
                   f'Easy: {tier["easy"]} | Medium: {tier["medium"]} | Hard: {tier["hard"]}',
                   'Anti-repetição: SQLite por grupo; alternativas balanceadas',
                   'Visual: Behanc kit 1200 px',
                   'Matérias mais presentes:']
            lines.extend(f'{subject}: {count}' for subject,count in stats.most_common(15))
            await service.bot.send_message(chat_id=update.effective_chat.id,text='\n'.join(lines))
        app.add_handler(CommandHandler('quizstats',quizstats))
    LOG.info('MG98 QUIZ | installed | original=%d added=%d total=%d subjects=%d',
             original,added,len(instance._pool),len({q.category for q in instance._pool}))
