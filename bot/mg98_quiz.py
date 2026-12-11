"""BEHANC quiz editorial + visual reforge (additive, preserves v60 DB/contracts)."""
from __future__ import annotations
import io
import json
import logging
import os
import random
import re
import sqlite3
import time
from collections import Counter
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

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


@lru_cache(maxsize=64)
def _font(size,bold=False):
    fonts=('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
           '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
    try: return ImageFont.truetype(fonts[0 if bold else 1],size)
    except OSError: return ImageFont.load_default()


def wrap_text(draw, value, width, size, bold=False):
    face=_font(size,bold); rows=[]; line=''
    for word in str(value).split():
        test=(line+' '+word).strip()
        if draw.textbbox((0,0),test,font=face)[2] <= width or not line:
            line=test
        else:
            rows.append(line);line=word
    if line: rows.append(line)
    return rows


def render_ios(q):
    """One 1536x864 JPEG; true Gaussian-blurred panel, no neon/UV or fabricated data."""
    visual=q.visual
    if not isinstance(visual,dict):
        # Unlike medium/hard, easy mode may legitimately omit a photo.
        raise ValueError('Visual stimulus not supplied for this question')
    w,h=1536,864
    base=Image.new('RGB',(w,h),'#050608')
    bg=ImageDraw.Draw(base)
    for y in range(h):
        lum=int(6+16*y/h)
        bg.line((0,y,w,y),fill=(lum,lum+1,lum+3))
    # The backdrop is softened behind a translucent glass card.
    for x,y,r in ((315,210,230),(1130,760,260),(1320,120,125)):
        bg.ellipse((x-r,y-r,x+r,y+r),fill=(28,30,35))
    base=base.filter(ImageFilter.GaussianBlur(46)).convert('RGBA')
    overlay=Image.new('RGBA',(w,h),(0,0,0,0))
    d=ImageDraw.Draw(overlay)
    d.rounded_rectangle((60,52,1476,818),radius=38,fill=(12,14,18,228),outline=(100,107,113,155),width=2)
    d.rounded_rectangle((88,79,1448,162),radius=20,fill=(29,32,37,180),outline=(90,95,102,75),width=1)
    d.text((125,99),'BEHANC  /  QUIZ',font=_font(30,True),fill='#FCFCFC')
    tier={'easy':'FÁCIL','medium':'MÉDIO','hard':'DIFÍCIL'}.get(q.difficulty,'QUIZ')
    tag=f'{str(q.category).upper()[:48]}   •   {tier}'
    tag_font=_font(18,True)
    extent=d.textbbox((0,0),tag,font=tag_font)[2]
    d.text((1410-extent,110),tag,font=tag_font,fill='#BDC4CC')
    d.text((119,192),'QUESTÃO',font=_font(20,True),fill='#969FA8')
    size=32
    while size>=20:
        lines=wrap_text(d,q.question,1260,size,True)
        if len(lines)<=4 and all(d.textbbox((0,0),line,font=_font(size,True))[2]<1270 for line in lines):break
        size-=2
    ypos=242
    for line in lines[:5]:
        d.text((120,ypos),line,font=_font(size,True),fill='#F3F4F6')
        ypos+=size+13
    d.line((120,420,1416,420),fill=(140,145,152,90),width=2)
    title=str(visual.get('title') or 'ANÁLISE DO ENUNCIADO')[:74]
    subtitle=str(visual.get('subtitle') or 'Examine os dados apresentados antes de responder.')
    d.text((128,446),title,font=_font(25,True),fill='#E9ECF1')
    yy=485
    for line in wrap_text(d,subtitle,1210,17)[:2]:
        d.text((128,yy),line,font=_font(17),fill='#A8B0BA');yy+=25
    kind=visual.get('kind')
    if kind=='bar':
        bars=visual.get('bars') or []
        if not 2<=len(bars)<=6:raise ValueError('bad graph bar count')
        numbers=[float(v) for _,v in bars]
        if any(v<0 for v in numbers) or max(numbers)<=0:raise ValueError('bad graph values')
        scale=max(numbers)
        d.line((155,741,1380,741),fill='#889099',width=2)
        cell=1200//len(bars)
        for i,(label,val) in enumerate(bars):
            x=172+i*cell; height=int(float(val)/scale*165)
            d.rounded_rectangle((x,741-height,x+max(55,cell-65),741),radius=12,fill=(146,160,172,190))
            d.text((x,751),str(label)[:16],font=_font(15),fill='#E8EDF1')
            d.text((x,716-height),str(val)[:16],font=_font(16,True),fill='white')
    elif kind=='table':
        cols=visual.get('columns') or []; rows=visual.get('rows') or []
        if not 2<=len(cols)<=4 or not 1<=len(rows)<=6:raise ValueError('invalid table')
        x0=128;y0=535;cw=1260//len(cols);rh=min(39,220//(len(rows)+1))
        for j,head in enumerate(cols):
            x=x0+j*cw;d.rounded_rectangle((x+1,y0,x+cw-4,y0+rh-2),radius=6,fill=(72,78,88,225))
            d.text((x+12,y0+7),str(head)[:22],font=_font(15,True),fill='white')
        for i,row in enumerate(rows):
            for j,value in enumerate(row[:len(cols)]):
                x=x0+j*cw;y=y0+(i+1)*rh
                d.rounded_rectangle((x+1,y,x+cw-4,y+rh-2),radius=6,fill=(42,46,53,205) if i%2==0 else (34,38,44,215))
                d.text((x+12,y+7),str(value)[:23],font=_font(15),fill='#DFE3E8')
    elif kind=='passage':
        y=536
        for paragraph in visual.get('paragraphs',[])[:3]:
            for line in wrap_text(d,paragraph,1200,19)[:3]:
                if y>741:break
                d.text((132,y),line,font=_font(19),fill='#D8DCE0');y+=30
            y+=6
    elif kind=='sequence':
        y=540
        for line in visual.get('lines',[])[:4]:
            d.text((132,y),str(line)[:88],font=_font(23,True),fill='#E1E5E9');y+=45
    else:
        d.rounded_rectangle((125,542,1405,737),radius=22,fill=(37,41,47,210),outline=(110,118,128,80))
        d.text((158,566),'LEITURA CRÍTICA',font=_font(20,True),fill='#F5F6F8')
        for i,line in enumerate(wrap_text(d,'Analise as informações, compare as alternativas e escolha somente a opção sustentada pelo enunciado.',1140,20)[:3]):
            d.text((158,618+i*34),line,font=_font(20),fill='#C4CBD2')
    d.line((122,778,1408,778),fill=(140,145,152,90),width=1)
    d.text((126,790),'BEHANC  •  CONHECIMENTO E RACIOCÍNIO',font=_font(14),fill='#A6ADB5')
    out=Image.alpha_composite(base,overlay).convert('RGB')
    buffer=io.BytesIO();out.save(buffer,format='JPEG',quality=91,optimize=True,subsampling=0)
    return buffer.getvalue()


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
                   'Visual: iOS Black 1536×864',
                   'Matérias mais presentes:']
            lines.extend(f'{subject}: {count}' for subject,count in stats.most_common(15))
            await service.bot.send_message(chat_id=update.effective_chat.id,text='\n'.join(lines))
        app.add_handler(CommandHandler('quizstats',quizstats))
    LOG.info('MG98 QUIZ | installed | original=%d added=%d total=%d subjects=%d',
             original,added,len(instance._pool),len({q.category for q in instance._pool}))
