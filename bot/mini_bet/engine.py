"""Transactional SQLite game engine. No payments, transfers or redemption."""
from __future__ import annotations
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from ..arena_core import GAMES, evaluate

TTL = 600
MAX_STAKE = 500
LABELS = {
 'dice':'Dados', 'd20':'D20', 'coin':'Moeda', 'number':'Número',
 'thousand':'Milhar', 'cards':'Cartas', 'wheel':'Roleta',
 'doubledice':'Dados Duplos', 'tripledice':'Dados Triplos', 'darts':'Dardos',
 'domino':'Dominó', 'gems':'Joias', 'highfive':'Corrida de Pontos',
 'jackpot':'Símbolos', 'closest7':'Sete'
}
# MG_BET_GAMEPLAY_62819: meaningful one-tap games; old finished records still readable.
PLAYABLE_GAMES=('dice', 'd20', 'coin', 'cards', 'wheel', 'doubledice', 'tripledice', 'darts', 'gems', 'highfive', 'jackpot', 'closest7')
SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=10000;
CREATE TABLE IF NOT EXISTS arena_accounts (
 chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, nickname TEXT NOT NULL,
 balance INTEGER NOT NULL DEFAULT 1000 CHECK(balance>=0),
 wins INTEGER NOT NULL DEFAULT 0, losses INTEGER NOT NULL DEFAULT 0,
 draws INTEGER NOT NULL DEFAULT 0, played INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(chat_id,user_id));
CREATE TABLE IF NOT EXISTS arena_seen (
 chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,username TEXT NOT NULL,
 nickname TEXT NOT NULL,last_seen REAL NOT NULL,PRIMARY KEY(chat_id,user_id));
CREATE INDEX IF NOT EXISTS arena_name_lookup ON arena_seen(chat_id,username,last_seen DESC);
CREATE TABLE IF NOT EXISTS mgmini_matches (
 id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, thread_id INTEGER,
 host_id INTEGER NOT NULL, guest_id INTEGER NOT NULL,
 host_name TEXT NOT NULL,guest_name TEXT NOT NULL,
 game TEXT, stake INTEGER CHECK(stake IS NULL OR stake BETWEEN 1 AND 500),
 status TEXT NOT NULL CHECK(status IN ('invited','ready','finished','declined','cancelled','expired')),
 created REAL NOT NULL,expires REAL NOT NULL, finished REAL,
 message_id INTEGER NOT NULL DEFAULT 0, seed TEXT, commitment TEXT,
 outcome TEXT, winner_id INTEGER);
CREATE INDEX IF NOT EXISTS mgmini_expiry ON mgmini_matches(status,expires);
CREATE INDEX IF NOT EXISTS mgmini_member ON mgmini_matches(chat_id,host_id,guest_id,created);
CREATE UNIQUE INDEX IF NOT EXISTS mgmini_active_pair ON mgmini_matches(
 chat_id, MIN(host_id,guest_id), MAX(host_id,guest_id)) WHERE status IN ('invited','ready');
CREATE TABLE IF NOT EXISTS mgmini_outbox (
 id TEXT PRIMARY KEY,chat_id INTEGER NOT NULL,thread_id INTEGER,
 status TEXT NOT NULL CHECK(status IN ('pending','sending','sent','uncertain')),
 payload TEXT NOT NULL,created REAL NOT NULL,sent_at REAL);
"""

class ArenaError(ValueError): pass


def _row(conn, query, params=()):
    row = conn.execute(query, params).fetchone()
    return dict(row) if row is not None else None


def _account(conn, chat, user, name):
    conn.execute('INSERT OR IGNORE INTO arena_accounts(chat_id,user_id,nickname) VALUES(?,?,?)',
                 (chat,user,name[:60]))
    conn.execute('UPDATE arena_accounts SET nickname=? WHERE chat_id=? AND user_id=?',
                 (name[:60],chat,user))


def _expire_locked(c, now):
    expired=c.execute("SELECT id,chat_id,host_id,stake,status FROM mgmini_matches WHERE status IN ('invited','ready') AND expires<=? LIMIT 100",(now,)).fetchall()
    for m in expired:
        if m['status']=='ready':
            c.execute('UPDATE arena_accounts SET balance=balance+? WHERE chat_id=? AND user_id=?',
                      (m['stake'],m['chat_id'],m['host_id']))
        c.execute("UPDATE mgmini_matches SET status='expired',finished=? WHERE id=? AND status IN ('invited','ready')", (now,m['id']))
    # Preserve reservations from the previous chat-based Arena until their TTL ends.
    # The legacy callback handlers are no longer registered after installing this patch.
    has_old=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='arena_matches'").fetchone()
    if has_old:
        old=c.execute("SELECT id,chat_id,player_a,points FROM arena_matches WHERE status='pending' AND expires_at<=? LIMIT 100",(now,)).fetchall()
        for m in old:
            c.execute("UPDATE arena_matches SET status='expired',finished_at=? WHERE id=? AND status='pending'",(now,m['id']))
            c.execute('UPDATE arena_accounts SET balance=balance+? WHERE chat_id=? AND user_id=?',
                      (m['points'],m['chat_id'],m['player_a']))
    return len(expired)


def _load(c, mid):
    m=_row(c,'SELECT * FROM mgmini_matches WHERE id=?',(mid,))
    if not m: raise ArenaError('Partida Não Encontrada.')
    return m


def _visible(m, user):
    if user not in (m['host_id'],m['guest_id']): raise ArenaError('Acesso Negado.')
    o=json.loads(m['outcome']) if m['outcome'] else None
    return {'viewer_id':user,'id':m['id'],'status':m['status'],'role':'host' if user==m['host_id'] else 'guest',
            'host':m['host_name'],'guest':m['guest_name'],'game':m['game'],
            'game_label':LABELS.get(m['game'],'') if m['game'] else '',
            'stake':m['stake'],'expires':m['expires'],
            'winner':m['winner_id'], 'outcome':o if m['status']=='finished' else None,
            'commitment':m['commitment'],
            'seed':m['seed'] if m['status']=='finished' else None}


def _evaluate_decisive(game, seed):
    """Fair repeat-until-not-tied with bounded fallback, reproducible by seed."""
    for i in range(32):
        derived=hmac.new(bytes.fromhex(seed), b'round:'+str(i).encode(),hashlib.sha256).hexdigest()
        outcome=evaluate(game,derived)
        if outcome['winner_index'] is not None:
            return {'round':i,'rolls':outcome['rolls'],'scores':outcome['scores'],
                    'winner_index':outcome['winner_index']}
    fallback=hmac.new(bytes.fromhex(seed),b'final-tie-break',hashlib.sha256).digest()[0]&1
    return {'round':32,'rolls':[], 'scores':[], 'winner_index':fallback}


class Engine:
 def __init__(self,path,clock=time.time):
    self.path=Path(path)
    self.clock=clock

 @contextmanager
 def connect(self):
    self.path.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(self.path,timeout=12, isolation_level=None)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA busy_timeout=10000')
    try:
        yield c
    finally:
        c.close()

 def init(self):
    with self.connect() as c:
        c.executescript(SCHEMA)
        c.executescript("""CREATE TABLE IF NOT EXISTS mgmini_delivery_attempts(
         id TEXT PRIMARY KEY,attempts INTEGER NOT NULL DEFAULT 0,
         available_at REAL NOT NULL DEFAULT 0,claimed_at REAL NOT NULL DEFAULT 0);
         CREATE INDEX IF NOT EXISTS mgmini_delivery_next ON mgmini_delivery_attempts(available_at);""")

 def transaction(self, handler):
    with self.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        try:
            result=handler(c)
            c.commit()
            return result
        except BaseException:
            c.rollback()
            raise

 def remember(self,chat,user,username,name):
    if not re.fullmatch(r'[A-Za-z0-9_]{5,32}', username or ''):
        return
    with self.connect() as c:
        c.execute('''INSERT INTO arena_seen(chat_id,user_id,username,nickname,last_seen)
           VALUES(?,?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET
           username=excluded.username,nickname=excluded.nickname,last_seen=excluded.last_seen''',
           (chat,user,username.lower(),name[:60],self.clock()))

 def resolve(self,chat,username):
    with self.connect() as c:
        return _row(c,'SELECT user_id,nickname FROM arena_seen WHERE chat_id=? AND username=? AND last_seen>? ORDER BY last_seen DESC LIMIT 1',
                    (chat,username.lower().lstrip('@'),self.clock()-7*86400))

 def invite(self,chat,host,guest,name_a,name_b,thread=None):
    if host==guest or guest<=0 or host<=0:raise ArenaError('Selecione Outro Participante.')
    mid=secrets.token_hex(12);now=self.clock()
    def tx(c):
        _expire_locked(c,now)
        _account(c,chat,host,name_a);_account(c,chat,guest,name_b)
        active=_row(c,"SELECT COUNT(*) n FROM mgmini_matches WHERE chat_id=? AND host_id=? AND status IN ('invited','ready')",(chat,host))
        if active['n']>=3: raise ArenaError('Limite De Três Convites Pendentes.')
        try:
            c.execute('''INSERT INTO mgmini_matches(id,chat_id,thread_id,host_id,guest_id,host_name,guest_name,status,created,expires)
                VALUES(?,?,?,?,?,?,?,'invited',?,?)''',(mid,chat,thread,host,guest,name_a[:60],name_b[:60],now,now+TTL))
        except sqlite3.IntegrityError as ex:
            raise ArenaError('Já Existe Uma Partida Entre Estes Participantes.') from ex
        return mid
    return self.transaction(tx)

 def bind_message(self,mid,message_id):
    def tx(c):
        cursor=c.execute('UPDATE mgmini_matches SET message_id=? WHERE id=? AND message_id=0', (message_id,mid))
        if cursor.rowcount!=1: raise ArenaError('Convite Indisponível.')
    self.transaction(tx)

 def state(self,mid,user):
    with self.connect() as c:
        m=_load(c,mid)
        d=_visible(m,user)
        account=_row(c,'SELECT balance,wins,losses,played FROM arena_accounts WHERE chat_id=? AND user_id=?', (m['chat_id'],user))
        d['balance']=account['balance'] if account else 0
        d['games']=[{'id':key,'name':LABELS[key]} for key in PLAYABLE_GAMES]
        return d

 def choose(self,mid,user,game,stake):
    if game not in PLAYABLE_GAMES or game not in GAMES:raise ArenaError('Jogo Inválido.')
    if type(stake) is not int or not 1<=stake<=MAX_STAKE:raise ArenaError('Escolha Entre 1 E 500 Pontos.')
    now=self.clock()
    def tx(c):
        _expire_locked(c,now)
        m=_load(c,mid)
        if user!=m['host_id']:raise ArenaError('Somente O Desafiante Pode Escolher.')
        if m['status']!='invited' or m['message_id']<=0:raise ArenaError('Partida Já Configurada Ou Expirada.')
        if _row(c,'SELECT balance b FROM arena_accounts WHERE chat_id=? AND user_id=?',(m['chat_id'],user))['b']<stake:
            raise ArenaError('Saldo Insuficiente.')
        seed=secrets.token_hex(32)
        c.execute('UPDATE arena_accounts SET balance=balance-? WHERE chat_id=? AND user_id=?',(stake,m['chat_id'],user))
        c.execute("UPDATE mgmini_matches SET status='ready',game=?,stake=?,seed=?,commitment=? WHERE id=? AND status='invited'",
                  (game,stake,seed,hashlib.sha256(bytes.fromhex(seed)).hexdigest(),mid))
        return _visible(_load(c,mid),user)
    return self.transaction(tx)

 def accept(self,mid,user):
    now=self.clock()
    def tx(c):
        _expire_locked(c,now)
        m=_load(c,mid)
        if user!=m['guest_id']: raise ArenaError('Somente O Convidado Pode Aceitar.')
        if m['status']=='finished': return _visible(m,user)
        if m['status']!='ready': raise ArenaError('Aguardando A Escolha Do Desafiante.')
        account=_row(c,'SELECT balance b FROM arena_accounts WHERE chat_id=? AND user_id=?',(m['chat_id'],user))
        if account is None or account['b']<m['stake']:raise ArenaError('Saldo Insuficiente.')
        result=_evaluate_decisive(m['game'],m['seed'])
        winner=m['host_id'] if result['winner_index']==0 else m['guest_id']
        loser=m['guest_id'] if winner==m['host_id'] else m['host_id']
        c.execute('UPDATE arena_accounts SET balance=balance-? WHERE chat_id=? AND user_id=?',(m['stake'],m['chat_id'],user))
        c.execute('UPDATE arena_accounts SET balance=balance+?,wins=wins+1,played=played+1 WHERE chat_id=? AND user_id=?',
                  (m['stake']*2,m['chat_id'],winner))
        c.execute('UPDATE arena_accounts SET losses=losses+1,played=played+1 WHERE chat_id=? AND user_id=?', (m['chat_id'],loser))
        c.execute("UPDATE mgmini_matches SET status='finished',winner_id=?,finished=?,outcome=? WHERE id=? AND status='ready'",
                  (winner,now,json.dumps(result,separators=(',',':')),mid))
        label=m['host_name'] if winner==m['host_id'] else m['guest_name']
        lost=m['guest_name'] if winner==m['host_id'] else m['host_name']
        payload=json.dumps({'winner':label,'loser':lost,'stake':m['stake'],'points':m['stake']},ensure_ascii=False)
        c.execute('INSERT INTO mgmini_outbox(id,chat_id,thread_id,status,payload,created) VALUES(?,?,?,\'pending\',?,?)',
                  (mid,m['chat_id'],m['thread_id'],payload,now))
        return _visible(_load(c,mid),user)
    return self.transaction(tx)

 def close_invite(self,mid,user,action):
    if action not in ('declined','cancelled'):raise ArenaError('Ação Inválida.')
    def tx(c):
        now=self.clock();_expire_locked(c,now)
        m=_load(c,mid)
        permitted=m['host_id'] if action=='cancelled' else m['guest_id']
        if user!=permitted:raise ArenaError('Sem Permissão.')
        if m['status'] in ('declined','cancelled'):return _visible(m,user)
        if m['status'] not in ('invited','ready'):raise ArenaError('Partida Encerrada.')
        if m['status']=='ready':
            c.execute('UPDATE arena_accounts SET balance=balance+? WHERE chat_id=? AND user_id=?',
                      (m['stake'],m['chat_id'],m['host_id']))
        c.execute('UPDATE mgmini_matches SET status=?,finished=? WHERE id=?',(action,now,mid))
        return _visible(_load(c,mid),user)
    return self.transaction(tx)

 def stats(self,chat,user):
    with self.connect() as c:
        return _row(c,'SELECT balance,wins,losses,draws,played FROM arena_accounts WHERE chat_id=? AND user_id=?',(chat,user))

 def maintenance(self):
    now=self.clock()
    def tx(c):
        expired=_expire_locked(c,now)
        # Only recover jobs claimed by this version. Older uncertain jobs may
        # already have sent a separate message and are intentionally not retried.
        c.execute("""UPDATE mgmini_outbox SET status='pending' WHERE status='sending'
         AND id IN (SELECT id FROM mgmini_delivery_attempts WHERE claimed_at>0 AND claimed_at<?)""",
         (now-120,))
        return expired
    return self.transaction(tx)

 def delivery_info(self,mid):
    with self.connect() as c:
        return _row(c,'SELECT id,chat_id,thread_id,message_id,status FROM mgmini_matches WHERE id=?',(mid,))

 def claim_outbox(self):
    now=self.clock()
    def tx(c):
        entry=_row(c,"""SELECT o.* FROM mgmini_outbox o LEFT JOIN mgmini_delivery_attempts d ON d.id=o.id
         WHERE o.status='pending' AND (d.available_at IS NULL OR d.available_at<=?)
         ORDER BY o.created LIMIT 1""",(now,))
        if entry:
            c.execute("UPDATE mgmini_outbox SET status='sending' WHERE id=? AND status='pending'",(entry['id'],))
            c.execute("""INSERT INTO mgmini_delivery_attempts(id,attempts,available_at,claimed_at)
             VALUES(?,0,0,?) ON CONFLICT(id) DO UPDATE SET claimed_at=excluded.claimed_at""",
             (entry['id'],now))
        return entry
    return self.transaction(tx)

 def defer_outbox(self,mid):
    now=self.clock()
    def tx(c):
        row=_row(c,'SELECT attempts FROM mgmini_delivery_attempts WHERE id=?',(mid,))
        attempt=min(20, (row['attempts'] if row else 0)+1)
        pause=min(240, 3*(2**min(attempt-1,6)))
        c.execute("""INSERT INTO mgmini_delivery_attempts(id,attempts,available_at,claimed_at)
          VALUES(?,?,?,0) ON CONFLICT(id) DO UPDATE SET attempts=excluded.attempts,
          available_at=excluded.available_at,claimed_at=0""",(mid,attempt,now+pause))
        c.execute("UPDATE mgmini_outbox SET status='pending' WHERE id=? AND status='sending'",(mid,))
    self.transaction(tx)

 def mark_outbox(self,mid,status):
    if status not in ('sent','uncertain'):raise ArenaError('Estado Inválido.')
    def tx(c):
        c.execute("UPDATE mgmini_outbox SET status=?,sent_at=? WHERE id=? AND status='sending'",
                  (status,self.clock(),mid))
        c.execute('DELETE FROM mgmini_delivery_attempts WHERE id=?',(mid,))
    self.transaction(tx)

 def outbox_health(self):
    with self.connect() as c:
        return [dict(r) for r in c.execute('SELECT status,COUNT(*) n FROM mgmini_outbox GROUP BY status')]
