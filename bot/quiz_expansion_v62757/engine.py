"""Reliable locally authored quiz engine for Telegram.

Data is persistent per chat; reservations are idempotent and a question must be
published successfully before the history marks it used. Original score totals
remain compatible with /qw and the written quiz.
"""
from __future__ import annotations
from ..responsive_v62852.compat import publish_compatible as _be52_publish  # BEHANC_RESPONSIVE_62852

import asyncio
import hashlib
import io
import json
import logging
import math
import random
import secrets
import sqlite3
import textwrap
import time
import unicodedata
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from .generator import create as generate_parametric
from .quiz_subjects_v62760 import curated_subject_bank  # MG_BEHANC_QUIZ_v62760
from telegram.ext import ApplicationHandlerStop, CommandHandler, PollAnswerHandler

LOG = logging.getLogger('media_guard.quiz_expansion_v62757')
LEVELS = ('easy', 'medium', 'hard')
VERSION = '6.27.58'
ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Question:
    tier: str
    category: str
    question: str
    options: tuple[str, str, str, str]
    correct: int
    key: str
    visual: dict | None = None


@dataclass(frozen=True)
class ReservedQuestion:
    difficulty: str
    category: str
    question: str
    options: tuple[str, str, str, str]
    correct: int
    key: str
    visual: dict | None
    token: str
    chat_id: int
    kind: str


def normalize(value: str) -> str:
    value = unicodedata.normalize('NFKC', str(value)).casefold()
    return ' '.join(value.split())


def question_key(tier: str, question: str) -> str:
    # Stable over restarts and independent from positions in the old quiz bank.
    return hashlib.sha256((normalize(tier) + '\0' + normalize(question)).encode('utf8')).hexdigest()[:32]


def make_question(tier: str, category: str, question: str, options: list | tuple,
                  correct: int, visual: dict | None = None) -> Question:
    if tier not in LEVELS or not 6 <= len(question) <= 290:
        raise ValueError('invalid level or question')
    if len(options) != 4 or not 0 <= int(correct) < 4:
        raise ValueError('invalid options')
    opts = tuple(str(x).strip() for x in options)
    if any(not x or len(x) > 95 for x in opts) or len({normalize(x) for x in opts}) != 4:
        raise ValueError('invalid or duplicated choice')
    if visual is not None and not isinstance(visual, dict):
        raise ValueError('invalid visual stimulus')
    # BEHANC_QUIZ_62769: Do not fabricate an image for ordinary text-only polls.
    # A visual is required only for genuine stimulus such as a chart/table/passage.
    return Question(tier, str(category), str(question), opts, int(correct),
                    question_key(tier, question), visual)


def numbered_choices(correct_value: int | str, distractors: tuple | list, seed: int):
    opts = [str(x) for x in (correct_value, *distractors)]
    if len(opts) != 4 or len(set(opts)) != 4:
        raise ValueError('non-unique generated options')
    rng = random.Random(seed)
    rng.shuffle(opts)
    return tuple(opts), opts.index(str(correct_value))


def arrange_poll_options(options,correct,previous,rng=None):
    """Select a cryptographically randomized, recently underused correct slot.

    Keeps answer semantics, the persisted right_index and vote scoring in sync.
    Does not change question_key, selections from another group or translations.
    """
    rng=rng or random.SystemRandom()
    if len(options)!=4 or not 0<=correct<4:
        raise ValueError('Invalid quiz options')
    counts=Counter(int(n) for n in previous if isinstance(n,int) and 0<=n<4)
    lowest=min(counts.get(i,0) for i in range(4))
    # Bias to less-used slots, randomly resolve ties. No fixed A/B/C/D cycle.
    eligible=[i for i in range(4) if counts.get(i,0)==lowest]
    index=rng.choice(eligible)
    answer=options[correct]
    wrong=[x for j,x in enumerate(options) if j!=correct]
    rng.shuffle(wrong)
    wrong.insert(index,answer)
    return tuple(wrong),index


def procedural_bank() -> list[Question]:
    """Deterministic arithmetic and logic variants with verified answer keys."""
    result = []
    # Each parameterized problem is an independently worded, stable question.
    for k in range(1, 71):
        p = (k % 8 + 1) * 5
        price = 100 + (k % 18) * 20
        outcome = price * (100 - p) // 100
        options, right = numbered_choices(outcome, (outcome + 5, outcome + 10, outcome - 5), k)
        result.append(make_question('easy', 'Matemática financeira',
            f'Um item custa R$ {price} e recebe desconto de {p}%. Qual o novo preço em reais?',
            options, right))
    for k in range(1, 71):
        x = 3 + k
        a = 2 + k % 8
        b = 1 + k % 17
        total = a*x + b
        options, right = numbered_choices(x, (x+1,x-1,x+2), k+300)
        result.append(make_question('medium', 'Álgebra',
            f'Se {a}x + {b} = {total}, qual é o valor de x?', options, right))
    for k in range(1, 71):
        a = 3 + k % 20
        b = 4 + (k * 3) % 25
        c = a+b
        d = math.gcd(a,c)
        num,den = a//d,c//d
        frac = f'{num}/{den}'
        option_set = [f'{num+1}/{den}',f'{num}/{den+1}',f'{num+2}/{den}']
        options, right = numbered_choices(frac, option_set, k+600)
        result.append(make_question('medium', 'Probabilidade',
            f'Em uma urna há {a} fichas azuis e {b} fichas vermelhas. Qual é a probabilidade de retirar uma azul, em fração simplificada?',
            options, right))
    for k in range(1, 81):
        a = 8 + k
        b = 7 + (k*2)
        c = 6 + (k*3)
        d = 5 + (k*4)
        total = a+b+c+d
        highest = max(a,b,c,d)
        if len({a,b,c,d}) != 4:
            continue
        letters = ['A','B','C','D']
        correct_label = letters[[a,b,c,d].index(highest)]
        result.append(make_question('easy', 'Leitura de dados',
            f'Uma pesquisa registrou A={a}, B={b}, C={c} e D={d} votos. Qual opção recebeu mais votos?',
            letters, letters.index(correct_label)))
    for k in range(1, 81):
        first = 3 + k
        delta = k % 11 + 2
        fifth = first + 4*delta
        opts, index = numbered_choices(fifth, (fifth-delta, fifth+delta, fifth-1), k+900)
        result.append(make_question('medium', 'Sequências',
            f'Na progressão {first}, {first+delta}, {first+2*delta}, {first+3*delta}, ... qual é o quinto termo?',
            opts,index))
    for k in range(1, 81):
        n = 10 + k
        odd_sum = n*n
        # Each is based on sum of first n positive odd integers = n².
        options,index = numbered_choices(odd_sum, (odd_sum+n,odd_sum-n,odd_sum+2*n), k+1200)
        result.append(make_question('hard', 'Padrões algébricos',
            f'Qual é a soma dos primeiros {n} números ímpares positivos?', options,index))
    for k in range(1, 81):
        a = 2+k
        b = 2 + (k*3) % 30
        c = a + b
        # Count multiples of 2 or 3 up to 6 * c.
        up = 6*c
        value = up//2 + up//3 - up//6
        options,index = numbered_choices(value, (value-1,value+1,value+up//6), k+1500)
        result.append(make_question('hard', 'Contagem e conjuntos',
            f'Quantos inteiros de 1 a {up} são divisíveis por 2 ou por 3?', options,index))
    return result


def visual_bank() -> list[Question]:
    result = []
    # Medium: bar charts and study timetable data.
    for k in range(1, 46):
        vals = [18 + k, 15 + k*2, 24 + k, 12 + k*3]
        # All questions ask for an actual arithmetic sum from the displayed chart.
        val = vals[1]+vals[3]
        opts, right = numbered_choices(val, (val-4,val+4,val+9), k+1700)
        visual = {'kind':'bar', 'title':'ANÁLISE DE GRÁFICO',
                  'subtitle':'Produção semanal por setor (unidades)',
                  'bars':[('Setor A',vals[0]),('Setor B',vals[1]),('Setor C',vals[2]),('Setor D',vals[3])],
                  'note':'Os dados representam unidades produzidas em uma semana.'}
        result.append(make_question('medium','Interpretação de gráficos',
            f'Dados do gráfico {k}: qual é a produção conjunta dos setores B e D?',opts,right,visual))
    for k in range(1, 46):
        start = 30+k
        doses = [start, start+5, start+9, start+16]
        increase = doses[-1]-doses[0]
        opts,right = numbered_choices(increase,(increase-3,increase+4,increase+7),k+1900)
        visual = {'kind':'table','title':'TABELA EXPERIMENTAL',
                  'subtitle':'Leituras de um sensor ao longo de quatro etapas',
                  'columns':['Etapa','Medição'],
                  'rows':[['Inicial',str(doses[0])],['Etapa 1',str(doses[1])],['Etapa 2',str(doses[2])],['Final',str(doses[3])]],
                  'note':'Use a diferença entre as leituras final e inicial.'}
        result.append(make_question('medium','Leitura de tabelas',
            f'Na tabela experimental {k}, qual foi a variação total da medição?',opts,right,visual))
    # Hard: higher-order interpretation of controlled data and weighted means.
    for k in range(1, 46):
        n1=6+k%9
        n2=9+k%8
        mean1=12+k%6
        mean2=19+k%9
        weighted = (n1*mean1+n2*mean2)/(n1+n2)
        # Present to 2 decimal places. Distractors deliberately separated.
        ans=f'{weighted:.2f}'
        distractors=(f'{(mean1+mean2)/2:.2f}',f'{weighted+1.00:.2f}',f'{weighted-1.00:.2f}')
        if len(set((ans,*distractors)))!=4: continue
        opts,right=numbered_choices(ans,distractors,k+2200)
        visual={'kind':'table','title':'ESTATÍSTICA APLICADA',
                'subtitle':'Duas turmas e seus resultados médios',
                'columns':['Turma','Alunos','Média'],
                'rows':[['Grupo 1',str(n1),str(mean1)],['Grupo 2',str(n2),str(mean2)]],
                'note':'A média global depende do tamanho de cada grupo.'}
        result.append(make_question('hard','Estatística',
            f'Na tabela de turmas do estudo {k}, qual é a média ponderada global com duas casas decimais?',opts,right,visual))
    for k in range(1, 46):
        control_before=40+k
        control_after=control_before + 2
        treatment_before=30+k
        treatment_after=treatment_before + (7+k%6)
        did=(treatment_after-treatment_before)-(control_after-control_before)
        opts,right=numbered_choices(did,(did-2,did+2,did+5),k+2500)
        visual={'kind':'table','title':'DESENHO EXPERIMENTAL',
                'subtitle':'Comparação antes e depois (mesma unidade)',
                'columns':['Grupo','Antes','Depois'],
                'rows':[['Controle',str(control_before),str(control_after)],
                        ['Intervenção',str(treatment_before),str(treatment_after)]],
                'note':'Calcule a diferença das variações entre os dois grupos.'}
        result.append(make_question('hard','Método científico',
            f'No experimento {k}, qual é a diferença entre a variação do grupo intervenção e a do controle?',opts,right,visual))
    return result


@lru_cache(maxsize=1)
def catalog() -> tuple[Question, ...]:
    data = json.loads((ROOT / 'bank.json').read_text(encoding='utf8'))
    raw: list[Question] = []
    for group in data.get('packs', []):
        for entry in group['questions']:
            raw.append(make_question(entry[0],group['subject'],entry[1],entry[2],entry[3],entry[4] if len(entry)>4 else None))
    # Retain existing reviewed questions and the clean-suite catalog.
    try:
        from ..quiz_cognitive import OBJECTIVE
        raw.extend(make_question(tier,subject,q,options,right)
                   for tier,subject,q,options,right in OBJECTIVE)
    except ImportError:
        pass
    raw.extend(procedural_bank())
    raw.extend(visual_bank())
    raw.extend(curated_subject_bank(make_question))  # MG_BEHANC_QUIZ_v62760
    unique = {}
    for item in raw:
        if item.key in unique:
            # Prefer visual variant if an exact question is also in the text bank.
            if item.visual is not None:
                unique[item.key] = item
        else:
            unique[item.key] = item
    ordered = tuple(unique.values())
    if min(sum(q.tier==level for q in ordered) for level in LEVELS) < 35:
        raise ValueError('insufficient validated questions in quiz catalog')
    return ordered


class QuizEngine:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / 'quiz_cognitive.sqlite3'
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self._pool = catalog()
        self._by_key = {q.key:q for q in self._pool}
        self._rng = random.SystemRandom()
        self._setup()

    def _db(self):
        db = sqlite3.connect(self.path, timeout=12)
        db.execute('PRAGMA busy_timeout=12000')
        db.execute('PRAGMA journal_mode=WAL')
        return db

    def _setup(self):
        with closing(self._db()) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS mg57_history(
                    chat_id INTEGER NOT NULL, question_key TEXT NOT NULL,
                    difficulty TEXT NOT NULL, uses INTEGER NOT NULL DEFAULT 0,
                    last_sent REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY(chat_id,question_key));
                CREATE INDEX IF NOT EXISTS mg57_history_by_tier ON mg57_history(chat_id,difficulty,uses,last_sent);
                CREATE TABLE IF NOT EXISTS mg57_reservations(
                    token TEXT PRIMARY KEY, chat_id INTEGER NOT NULL,
                    question_key TEXT NOT NULL, reserved_at REAL NOT NULL,
                    UNIQUE(chat_id,question_key));
                CREATE INDEX IF NOT EXISTS mg57_reservations_by_chat ON mg57_reservations(chat_id,reserved_at);
                CREATE TABLE IF NOT EXISTS mg57_polls(
                    poll_id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL, question_key TEXT NOT NULL,
                    right_index INTEGER NOT NULL, created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS mg57_answers(
                    poll_id TEXT NOT NULL, user_id INTEGER NOT NULL,
                    selection INTEGER NOT NULL, is_correct INTEGER NOT NULL,
                    changed_at REAL NOT NULL, PRIMARY KEY(poll_id,user_id));
                CREATE INDEX IF NOT EXISTS mg57_polls_by_chat ON mg57_polls(chat_id,created_at);
                CREATE TABLE IF NOT EXISTS mg57_runs(chat_id INTEGER PRIMARY KEY, count INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS scores(
                    chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                    correct INTEGER NOT NULL DEFAULT 0,
                    incorrect INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(chat_id,user_id));
                CREATE TABLE IF NOT EXISTS mg57_migration(chat_id INTEGER PRIMARY KEY, migrated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS mg58_sequences(
                    chat_id INTEGER NOT NULL,
                    difficulty TEXT NOT NULL,
                    next_value INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(chat_id,difficulty));
            ''')
            db.commit()

    def _migrate_legacy(self, db, chat_id:int):
        if db.execute('SELECT 1 FROM mg57_migration WHERE chat_id=?',(chat_id,)).fetchone():
            return
        # Current legacy recent IDs are persisted indexes into OBJECTIVE.
        try:
            from ..quiz_cognitive import OBJECTIVE
            old_recent=db.execute('SELECT question_id,at FROM recent WHERE chat_id=? AND kind=?',
                                  (chat_id,'objective')).fetchall()
            for idx,at in old_recent:
                if isinstance(idx,int) and 0 <= idx < len(OBJECTIVE):
                    item=OBJECTIVE[idx]
                    key=question_key(item[0],item[2])
                    db.execute('INSERT OR IGNORE INTO mg57_history VALUES(?,?,?,1,?)',
                               (chat_id,key,item[0],float(at or time.time())))
        except (sqlite3.OperationalError, ImportError):
            pass
        db.execute('INSERT OR IGNORE INTO mg57_migration(chat_id,migrated_at) VALUES(?,?)',(chat_id,time.time()))

    def reserve(self, chat_id:int, difficulty:str='random', kind='quiz', prefer_visual=False)->ReservedQuestion:
        """Reserve a never-seen static question or a fresh on-demand parametric question.

        The generated sequence is claimed transactionally, so a restart or a
        concurrent request cannot reuse the same generated question in a group.
        """
        cid=int(chat_id)
        if difficulty not in (*LEVELS,'random','progressive',None):
            raise ValueError('Invalid difficulty')
        with closing(self._db()) as db:
            db.execute('BEGIN IMMEDIATE')
            self._migrate_legacy(db,cid)
            db.execute('DELETE FROM mg57_reservations WHERE reserved_at<?',(time.time()-180,))
            if difficulty in ('random','progressive',None):
                counter=db.execute('SELECT count FROM mg57_runs WHERE chat_id=?',(cid,)).fetchone()
                count=int(counter[0]) if counter else 0
                tier=('easy','medium','easy','hard','medium','easy','hard','medium')[count%8]
            else:
                tier=difficulty
                counter=db.execute('SELECT count FROM mg57_runs WHERE chat_id=?',(cid,)).fetchone()
                count=int(counter[0]) if counter else 0
            restricted={str(x[0]) for x in db.execute(
                'SELECT question_key FROM mg57_reservations WHERE chat_id=?',(cid,)).fetchall()}
            seen={str(x[0]) for x in db.execute(
                'SELECT question_key FROM mg57_history WHERE chat_id=? AND difficulty=?',(cid,tier)).fetchall()}
            fresh=[q for q in self._pool if q.tier==tier and q.key not in restricted and q.key not in seen]
            # At least every third published question is a new data-driven instance.
            # Unlike recycling, generation continues when the fixed catalog is exhausted.
            # MG_BEHANC_QUIZ_v62760 | finish the broad, reviewed subject bank before math-only generation
            use_generated=not fresh
            if use_generated:
                row=db.execute('SELECT next_value FROM mg58_sequences WHERE chat_id=? AND difficulty=?',
                               (cid,tier)).fetchone()
                serial=int(row[0]) if row else 0
                if serial >= 9_223_372_036_854_775_000:
                    raise RuntimeError('Quiz sequence exhausted its SQLite integer representation')
                # Advance on reservation, not commit: even failed photo-only attempts
                # cannot accidentally recreate an earlier question after a crash.
                db.execute("""INSERT INTO mg58_sequences(chat_id,difficulty,next_value)
                              VALUES(?,?,?) ON CONFLICT(chat_id,difficulty)
                              DO UPDATE SET next_value=excluded.next_value""",(cid,tier,serial+1))
                dynamic=generate_parametric(tier,serial)
                chosen=make_question(dynamic['tier'],dynamic['category'],dynamic['question'],
                                     dynamic['options'],dynamic['correct'],dynamic['visual'])
                # Allow migration from a previous generated catalog without recycling.
                if chosen.key in seen or chosen.key in restricted:
                    raise RuntimeError('Generated question collision; transaction rolled back')
            else:
                # MG_BEHANC_QUIZ_v62760 | persistently balance subjects, not number of questions.
                # Each published question has an mg57_history row; querying it
                # avoids schema changes and preserves the original antirepetition.
                uses_by_subject=Counter()
                last_by_subject={}
                for question_key, uses, last_sent in db.execute(
                        'SELECT question_key,uses,last_sent FROM mg57_history WHERE chat_id=?',(cid,)):
                    prev=self._by_key.get(str(question_key))
                    if prev is None:
                        continue
                    uses_by_subject[prev.category]+=int(uses)
                    last_by_subject[prev.category]=max(
                        last_by_subject.get(prev.category,0),float(last_sent))
                subjects={q.category for q in fresh}
                min_uses=min(uses_by_subject.get(category,0) for category in subjects)
                balanced=[category for category in subjects
                          if uses_by_subject.get(category,0)==min_uses]
                # Least recently sent subject first; RNG only breaks exact ties.
                self._rng.shuffle(balanced)
                category=min(balanced,key=lambda name:last_by_subject.get(name,0))
                chosen=self._rng.choice([q for q in fresh if q.category==category])
            # BEHANC_QUIZ_62769: text-only medium/hard questions go straight to polls.
            # BEHANC_QUIZ_62769: randomize the actual Telegram poll answer position
            # using existing committed polls, not the author's catalogue ordering.
            positions=[int(r[0]) for r in db.execute(
                'SELECT right_index FROM mg57_polls WHERE chat_id=? '
                'ORDER BY created_at DESC LIMIT 64',(cid,)).fetchall()]
            shuffled,correct_index=arrange_poll_options(chosen.options,chosen.correct,positions,self._rng)
            token=secrets.token_urlsafe(24)
            db.execute('INSERT INTO mg57_reservations(token,chat_id,question_key,reserved_at) VALUES(?,?,?,?)',
                       (token,cid,chosen.key,time.time()))
            db.commit()
        return ReservedQuestion(chosen.tier,chosen.category,chosen.question,shuffled,
                                correct_index,chosen.key,chosen.visual,token,cid,kind)

    def commit(self, q:ReservedQuestion, poll_id:str, message_id:int):
        if not poll_id:
            raise ValueError('Telegram poll ID missing; cannot register quiz')
        with closing(self._db()) as db:
            db.execute('BEGIN IMMEDIATE')
            claimed=db.execute('SELECT 1 FROM mg57_reservations WHERE token=? AND chat_id=? AND question_key=?',
                               (q.token,q.chat_id,q.key)).fetchone()
            if not claimed:
                raise RuntimeError('Quiz reservation has expired')
            db.execute('INSERT INTO mg57_polls VALUES(?,?,?,?,?,?)',
                       (poll_id,q.chat_id,int(message_id),q.key,int(q.correct),time.time()))
            db.execute('''INSERT INTO mg57_history(chat_id,question_key,difficulty,uses,last_sent)
                VALUES(?,?,?,1,?) ON CONFLICT(chat_id,question_key)
                DO UPDATE SET uses=uses+1,last_sent=excluded.last_sent''',
                       (q.chat_id,q.key,q.difficulty,time.time()))
            db.execute('''INSERT INTO mg57_runs(chat_id,count) VALUES(?,1)
                          ON CONFLICT(chat_id) DO UPDATE SET count=count+1''',(q.chat_id,))
            db.execute('DELETE FROM mg57_reservations WHERE token=?',(q.token,))
            db.commit()

    def release(self, q:ReservedQuestion):
        with closing(self._db()) as db:
            db.execute('DELETE FROM mg57_reservations WHERE token=?',(q.token,))
            db.commit()

    def rollback_commit(self, q:ReservedQuestion, poll_id:str):
        """Revert a just-published poll only when no one has already voted."""
        with closing(self._db()) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM mg57_answers WHERE poll_id=? LIMIT 1',(poll_id,)).fetchone():
                return False
            db.execute('DELETE FROM mg57_polls WHERE poll_id=?',(poll_id,))
            db.execute('UPDATE mg57_history SET uses=uses-1 WHERE chat_id=? AND question_key=? AND uses>0',
                       (q.chat_id,q.key))
            db.execute('DELETE FROM mg57_history WHERE chat_id=? AND question_key=? AND uses<=0',
                       (q.chat_id,q.key))
            db.execute('UPDATE mg57_runs SET count=max(0,count-1) WHERE chat_id=?',(q.chat_id,))
            db.commit()
            return True

    def register_answer(self, poll_id:str, user_id:int, choices:tuple | list) -> bool:
        """Exactly one current grade per (poll,user), including Telegram vote changes."""
        if not poll_id or int(user_id)<=0:
            return False
        if len(choices)>1:
            return False
        option = int(choices[0]) if choices else None
        with closing(self._db()) as db:
            db.execute('BEGIN IMMEDIATE')
            poll=db.execute('SELECT chat_id,right_index,created_at FROM mg57_polls WHERE poll_id=?',
                            (poll_id,)).fetchone()
            if not poll or time.time()-float(poll[2])>86400*30:
                return False
            chat_id,right,_=poll
            old=db.execute('SELECT selection,is_correct FROM mg57_answers WHERE poll_id=? AND user_id=?',
                           (poll_id,int(user_id))).fetchone()
            if old is not None and option is not None and int(old[0])==option:
                return False
            if option is not None and not 0<=option<=3:
                return False
            change_correct = -int(old[1]) if old is not None else 0
            change_incorrect = -(1-int(old[1])) if old is not None else 0
            if option is None:
                db.execute('DELETE FROM mg57_answers WHERE poll_id=? AND user_id=?',(poll_id,int(user_id)))
            else:
                good=int(option==right)
                db.execute('''INSERT INTO mg57_answers VALUES(?,?,?,?,?)
                    ON CONFLICT(poll_id,user_id) DO UPDATE SET selection=excluded.selection,
                        is_correct=excluded.is_correct,changed_at=excluded.changed_at''',
                    (poll_id,int(user_id),option,good,time.time()))
                change_correct+=good
                change_incorrect+=1-good
            if old is None and option is None:
                return False
            db.execute('''INSERT INTO scores(chat_id,user_id,correct,incorrect) VALUES(?,?,?,?)
                ON CONFLICT(chat_id,user_id) DO UPDATE SET
                    correct=max(0,correct+excluded.correct),
                    incorrect=max(0,incorrect+excluded.incorrect)''',
                (chat_id,int(user_id),change_correct,change_incorrect))
            db.commit()
            return True

    def history(self,chat_id:int):
        with closing(self._db()) as db:
            return db.execute('SELECT question_key,uses FROM mg57_history WHERE chat_id=?',(chat_id,)).fetchall()

    def score(self, chat_id:int, user_id:int):
        with closing(self._db()) as db:
            return db.execute('SELECT correct,incorrect FROM scores WHERE chat_id=? AND user_id=?',
                              (chat_id,user_id)).fetchone() or (0,0)

    def info(self)->dict:
        counts=Counter(q.tier for q in self._pool)
        visual_counts=Counter(q.tier for q in self._pool if q.visual is not None)
        subjects=Counter(q.category for q in self._pool)
        return {'counts':dict(counts),'visual':dict(visual_counts),'subjects':dict(subjects),
                'parametric_templates': {'easy':10, 'medium':10, 'hard':10},
                'generation':'on_demand_without_recycling'}

    @staticmethod
    def render_stimulus(q:ReservedQuestion)->bytes:
        return render_stimulus(q)


@lru_cache(maxsize=80)
def font(size:int,bold=False,serif=False):
    if serif:
        name='DejaVuSerif-Bold.ttf' if bold else 'DejaVuSerif.ttf'
        candidates=(f'/usr/share/fonts/truetype/dejavu/{name}',)
    else:
        name='DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'
        candidates=(f'/usr/share/fonts/truetype/dejavu/{name}',)
    for loc in candidates:
        try: return ImageFont.truetype(loc,size)
        except OSError:pass
    return ImageFont.load_default()


def wrapped(draw, text:str, max_width:int, size:int, *, bold=False,serif=False):
    f=font(size,bold,serif)
    words=str(text).split()
    result=[]
    line=''
    for word in words:
        trial=(line+' '+word).strip()
        if draw.textbbox((0,0),trial,font=f)[2]<=max_width or not line:
            line=trial
        else:
            result.append(line)
            line=word
    if line:result.append(line)
    return result


@lru_cache(maxsize=64)
def _cached_stimulus(key:str, visual_json:str, question:str, category:str, tier:str)->bytes:
    visual=json.loads(visual_json)
    image=Image.new('RGB',(1536,864),'#e5e5e5')
    d=ImageDraw.Draw(image)
    d.rounded_rectangle((54,38,1482,825),radius=30,fill='#fafaf9',outline='#b0b0b0',width=3)
    d.rounded_rectangle((90,73,1445,161),radius=18,fill='#171717')
    _lang=visual.get('_language','pt')  # MG_MULTIGROUP_I18N_v62761
    _head={'en':'QUESTION BOOKLET','es':'CUADERNO DE PREGUNTAS','fr':'CAHIER DE QUESTIONS',
           'de':'FRAGENHEFT','it':'QUESTIONARIO','ar':'كتيب الأسئلة','ru':'СБОРНИК ВОПРОСОВ'}.get(_lang,'CADERNO DE QUESTÕES')
    _head={'en':'SUPPORTING MATERIAL','es':'MATERIAL DE APOYO','fr':'DOCUMENT D’APPUI',
           'de':'BEGLEITMATERIAL','it':'MATERIALE DI SUPPORTO'}.get(_lang,'MATERIAL DE APOIO')
    d.text((124,91),'BEHANC   |   '+_head,font=font(27,True),fill='white')  # MG_BEHANC_QUIZ_v62760
    d.text((125,131),f'{tier.upper()}   •   {category.upper()}',font=font(17),fill='#d3d3d3')

    # The image contains the actual question, not only an unrelated chart.
    _label={'en':'QUESTION','es':'PREGUNTA','fr':'QUESTION','de':'FRAGE',
            'it':'DOMANDA','ar':'السؤال','ru':'ВОПРОС'}.get(_lang,'ENUNCIADO')
    _label={'en':'REFERENCE','es':'REFERENCIA','fr':'RÉFÉRENCE',
            'de':'REFERENZ','it':'RIFERIMENTO'}.get(_lang,'REFERÊNCIA')
    d.text((124,184),_label,font=font(22,True),fill='#303030')  # MG_MULTIGROUP_I18N_v62761
    upper_question={
        'en':'Study the visual below and answer in the Telegram poll.',
        'es':'Examina el material y responde en la encuesta.',
        'fr':'Étudiez le document puis répondez dans le sondage.',
    }.get(_lang,'Analise o material abaixo e responda na enquete.')  # BEHANC_QUIZ_62769
    qfont_size=30
    while qfont_size>=20:
        lines=wrapped(d,upper_question,1244,qfont_size,bold=True)
        if len(lines)<=4:
            break
        qfont_size-=2
    qfont=font(qfont_size,True)
    y=222
    for line in lines[:5]:
        d.text((126,y),line,font=qfont,fill='#171717')
        y+=qfont_size+11
    d.line((126,395,1408,395),fill='#aaa',width=2)
    title=str(visual.get('title','DOCUMENTO DE PROVA'))[:58]
    subtitle=str(visual.get('subtitle','Analise a questão e selecione a alternativa.'))
    d.text((128,406),title,font=font(29,True,True),fill='#282828')
    summary=wrapped(d,subtitle,1150,18)
    for i,line in enumerate(summary[:2]):
        d.text((128,453+i*25),line,font=font(18),fill='#595959')

    kind=visual.get('kind','exam')
    if kind=='table':
        columns=visual.get('columns',[])
        rows=visual.get('rows',[])
        if not 2<=len(columns)<=4 or not 1<=len(rows)<=6:
            raise ValueError('Invalid examination table')
        x0,x1=128,1405
        top=505
        rh=max(31,min(47,240//(len(rows)+1)))
        cw=(x1-x0)//len(columns)
        for col,heading in enumerate(columns):
            x=x0+col*cw
            d.rectangle((x,top,x+cw,top+rh),fill='#343434')
            d.text((x+12,top+rh//2),str(heading)[:25],font=font(19,True),fill='white',anchor='lm')
        for r,row in enumerate(rows):
            for col,cell in enumerate(row[:len(columns)]):
                x=x0+col*cw
                yy=top+(r+1)*rh
                d.rectangle((x,yy,x+cw,yy+rh),fill='#e7e7e7' if r%2==0 else '#f5f5f5',outline='#b8b8b8')
                d.text((x+12,yy+rh//2),str(cell)[:27],font=font(19),fill='#262626',anchor='lm')
    elif kind=='bar':
        bars=visual.get('bars',[])
        if not 2<=len(bars)<=5:raise ValueError('Invalid examination bar data')
        val_max=max(float(v) for _,v in bars)
        if val_max<=0:raise ValueError('Invalid bar scale')
        axis=746
        d.line((200,axis,1370,axis),fill='#666',width=3)
        colw=1040//len(bars)
        for i,(name,value) in enumerate(bars):
            x=258+i*colw
            high=int(float(value)/val_max*195)
            d.rounded_rectangle((x,axis-high,x+max(60,colw//2),axis),radius=5,fill='#303030' if i%2 else '#777777')
            d.text((x+32,axis-high-21),str(value),font=font(18,True),fill='#202020',anchor='mm')
            d.text((x+36,axis+19),str(name)[:20],font=font(18),fill='#202020',anchor='mm')
    elif kind=='passage':
        yy=503
        for paragraph in visual.get('paragraphs',[])[:3]:
            for line in wrapped(d,str(paragraph),1200,21,serif=True)[:3]:
                if yy>758:break
                d.text((132,yy),line,font=font(21,serif=True),fill='#252525')
                yy+=32
            yy+=12
    elif kind=='sequence':
        yy=514
        for line in visual.get('lines',[])[:4]:
            d.text((134,yy),str(line)[:95],font=font(24,True),fill='#303030')
            yy+=53
    else:
        # Medium/hard legacy text questions get a legitimate illustrated exam
        # image containing the full statement; no fabricated external photo.
        d.rounded_rectangle((131,516,1402,723),radius=20,fill='#e9e9e9',outline='#bbb',width=2)
        d.text((164,536),'LEITURA E INTERPRETAÇÃO',font=font(22,True,True),fill='#252525')
        d.line((164,580,1368,580),fill='#bcbcbc',width=2)
        synopsis='Considere atentamente as informações fornecidas no enunciado e escolha uma única alternativa na enquete enviada em seguida.'
        yy=603
        for line in wrapped(d,synopsis,1154,20)[:3]:
            d.text((166,yy),line,font=font(20),fill='#333333')
            yy+=33

    d.line((128,785,1408,785),fill='#adadad',width=2)
    note=str(visual.get('note','Leia os dados da prova e marque uma alternativa na enquete seguinte.'))
    foot=wrapped(d,note,1250,16)
    if foot:
        d.text((129,797),foot[0],font=font(16),fill='#515151')
    out=io.BytesIO()
    image.save(out,format='JPEG',quality=90,optimize=True,subsampling=0)
    return out.getvalue()


def render_stimulus(q:ReservedQuestion)->bytes:
    if not q.visual:
        raise ValueError('Question has no image')
    visual_json=json.dumps(q.visual,ensure_ascii=False,sort_keys=True)
    return _cached_stimulus(q.key,visual_json,q.question,q.category,q.difficulty)


async def install_handler(update, context, service, level, prefer_visual=False):
    chat=update.effective_chat
    user=update.effective_user
    msg=update.effective_message
    if not chat or chat.type not in ('group','supergroup') or not user or (msg and getattr(msg,'sender_chat',None)):
        return
    try:
        await service.games.available(chat.id)
        gate=getattr(service,'gate',None)
        if gate is not None and not gate.allow(('quiz57_alias',chat.id),1,8):
            return
        await _be52_publish(service.automation.publish,chat.id,'quiz',difficulty=level,
                                         prefer_visual=prefer_visual)
    except Exception as exc:
        LOG.exception('quiz alias %s failure: %s',level,type(exc).__name__)
        await service.bot.send_message(chat_id=chat.id,text='Could not publish the quiz. Please try again.',
                                      message_thread_id=getattr(msg,'message_thread_id',None))


def install(app, service):
    if getattr(service,'quiz_engine_v62757',None):
        return
    engine=QuizEngine(service.config.data_dir)
    service.quiz_engine_v62757=engine
    async def easy(update,context):
        await install_handler(update,context,service,'easy')
    async def medium(update,context):
        await install_handler(update,context,service,'medium',prefer_visual=True)
    async def hard(update,context):
        await install_handler(update,context,service,'hard',prefer_visual=True)
    async def topics(update,context):
        info=engine.info()
        counts=info['counts']
        visual=info['visual']
        lines=['QUIZ | CATALOG V6.27.58',
               f'Total: {sum(counts.values())} distinct questions',
               f'Easy: {counts.get("easy",0)} | Medium: {counts.get("medium",0)} | Hard: {counts.get("hard",0)}',
               f'Visual prompts: medium {visual.get("medium",0)} | hard {visual.get("hard",0)}',
               'On-demand generated questions: 30 extra templates; no recycled questions.',
               'Commands: /quizeasy · /quizmed · /quizhard',
               'Also: /quiz easy|medium|hard|random · /quiz write',
               '', 'Subjects:']
        lines.extend(f'{category}: {amount}' for category,amount in sorted(info['subjects'].items()))
        await service.bot.send_message(chat_id=update.effective_chat.id,
                                       text='\n'.join(lines)[:3900],
                                       message_thread_id=getattr(update.effective_message,'message_thread_id',None))
        raise ApplicationHandlerStop()
    async def answer(update,context):
        poll_answer=getattr(update,'poll_answer',None)
        if not poll_answer or not getattr(poll_answer,'user',None):
            return
        try:
            await asyncio.to_thread(engine.register_answer,poll_answer.poll_id,
                                    int(poll_answer.user.id),poll_answer.option_ids)
            cards=getattr(service,'call_quiz_cards_v62754',None)
            if cards is not None:
                await cards.remember(poll_answer.user)
        except Exception as exc:
            LOG.warning('Poll answer scoring deferred: %s',type(exc).__name__)
    app.add_handler(CommandHandler('quizeasy',easy))
    app.add_handler(CommandHandler(['quizmed','quizmedium'],medium))
    app.add_handler(CommandHandler('quizhard',hard))
    app.add_handler(CommandHandler('quiztopics',topics),group=-1)
    app.add_handler(PollAnswerHandler(answer))
    LOG.info('Quiz v%s installed | catalog=%s | images=%s',VERSION,len(engine._pool),
             sum(1 for q in engine._pool if q.visual))
