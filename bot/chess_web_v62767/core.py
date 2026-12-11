"""Chess state functions; all moves are validated with python-chess."""
import chess
import random

VALUE={chess.PAWN:100,chess.KNIGHT:315,chess.BISHOP:335,chess.ROOK:500,chess.QUEEN:900,chess.KING:0}

def fresh(owner,room,chat,thread=None,target=None,owner_name=None,target_name=None):
    return {'id':room,'chat_id':chat,'thread_id':thread,'owner_id':owner,'target_id':target,
            'white_id':owner,'black_id':None,'mode':'select','fen':chess.STARTING_FEN,
            'moves':[],'version':0,'result':None,'undo_by':None,'created':__import__('time').time(),
            'white_name':owner_name or f'Player {owner}',
            'black_name':target_name or ('Engine' if target==-1 else None)}

def board_from_state(s):
    board=chess.Board()
    for entry in s['moves']:
        board.push_uci(entry['uci'])
    if board.fen()!=s['fen']:
        raise ValueError('Chess state integrity mismatch')
    return board

def snapshot(s):
    board=board_from_state(s);legal={}
    for m in board.legal_moves:
        key=chess.square_name(m.from_square)
        end=chess.square_name(m.to_square)
        if m.promotion:end+=chess.piece_symbol(m.promotion)
        legal.setdefault(key,[]).append(end)
    white=s.get('white_name') or f'Player {s["white_id"]}'
    black=('Engine' if s['mode']=='engine' else
           (s.get('black_name') or (f'Player {s["black_id"]}' if s.get('black_id') else
                                    ('Invited player' if s.get('target_id') else 'Awaiting opponent'))))
    result=s.get('result')
    winner='Draw' if result=='1/2-1/2' else (white if result=='1-0' else black if result=='0-1' else None)
    message=(f'{winner} wins · {result}' if result in ('1-0','0-1') else
             'Draw · ½–½' if result=='1/2-1/2' else None)
    return {k:s.get(k) for k in ('id','chat_id','owner_id','white_id','black_id','target_id','mode','fen','moves','version','result','undo_by')} | {'legal':legal,'turn':'white' if board.turn else 'black','check':board.is_check(), 'last_move':s['moves'][-1] if s['moves'] else None, 'white_name':white,'black_name':black, 'winner':winner,'result_message':message}  # BEHANC_CHESS_62769


def _material(board):
    val=0
    for piece in board.piece_map().values():
        val+=(VALUE[piece.piece_type] if piece.color==chess.BLACK else -VALUE[piece.piece_type])
    return val

def engine_move(board):
    """Lightweight bounded minimax; no network, no subprocess, stable resource budget."""
    moves=list(board.legal_moves)
    if not moves:return None
    moves.sort(key=lambda m:(board.is_capture(m),bool(m.promotion),board.gives_check(m)),reverse=True)
    best=None;best_score=-10**9
    for m in moves:
        board.push(m)
        if board.is_checkmate():score=100000
        else:
            replies=list(board.legal_moves)
            if len(replies)>28: replies.sort(key=board.is_capture,reverse=True);replies=replies[:28]
            score=100000
            for reply in replies:
                board.push(reply)
                score=min(score,_material(board))
                board.pop()
            if not replies:score=_material(board)
            score +=random.uniform(-8,8)
        board.pop()
        if score>best_score:best,best_score=m,score
    return best

def move(s,uci,user):
    if s['mode'] not in ('engine','pvp') or s['result']:
        raise ValueError('Game is not active')
    board=board_from_state(s)
    current=s['white_id'] if board.turn else s['black_id']
    if user!=current:raise PermissionError('Not your turn')
    try: m=chess.Move.from_uci(uci)
    except ValueError:raise ValueError('Invalid move')
    if m not in board.legal_moves:raise ValueError('Illegal move')
    san=board.san(m);board.push(m)
    s['moves'].append({'uci':uci,'san':san})
    s['fen']=board.fen()
    check_result(s,board)
    s['version']+=1
    return san

def engine_reply(s):
    board=board_from_state(s)
    if s['mode']!='engine' or s['result'] or board.turn!=chess.BLACK:return None
    m=engine_move(board)
    if m is None:check_result(s,board);return None
    san=board.san(m);board.push(m)
    s['moves'].append({'uci':m.uci(),'san':san})
    s['fen']=board.fen();check_result(s,board);s['version']+=1
    return san

def check_result(s,board=None):
    board=board or chess.Board(s['fen'])
    outcome=board.outcome(claim_draw=True)
    if outcome:s['result']=outcome.result()
    return s['result']

def undo(s,count):
    n=min(count,len(s['moves']))
    if n<=0:return 0
    del s['moves'][-n:]
    board=chess.Board()
    for entry in s['moves']:board.push_uci(entry['uci'])
    s['fen']=board.fen();s['result']=None;s['undo_by']=None;s['version']+=1
    return n
