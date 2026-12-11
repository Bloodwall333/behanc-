"""Local, explainable decisions. No universal Telegram word blacklist or AI claims."""
from __future__ import annotations
from collections import defaultdict, deque
from dataclasses import dataclass
import hashlib
import json
import re
import time
import unicodedata
from urllib.parse import urlsplit

SHORT = frozenset(('bit.ly','tinyurl.com','t.co','cutt.ly','is.gd','rb.gy','rebrand.ly','shorturl.at','t.ly','lnk.to','buff.ly','goo.gl'))
URL = re.compile(r'(?i)(?:https?://|www\.)[^\s<>]+|(?<![\w@])(?:[\w-]+\.)+(?:com|net|org|br|io|gg|co|app|dev|me|xyz|info|ru|tv|shop|site|ly)\b(?:/[^\s<>]*)?')
MENTION = re.compile(r'(?<!\w)@[A-Za-z0-9_]{5,32}')
AD = re.compile(r'\b(?:renda extra|ganhe dinheiro|lucro garantido|retorno garantido|investimento garantido|free crypto|guaranteed profit|earn money|double your|dobro do pix|rob[oô] do pix|clique e ganhe)\b')
SEX = re.compile(r'\b(?:pornografia|porn|nudes|conteudo sexual|material sexual|sexo explicito)\b')
MINORS = re.compile(r'\b(?:criancas|menores|child|children|underage|infantil)\b')
TRADE = re.compile(r'\b(?:vendo|compro|venda|comprar|selling|for sale|buy|encomenda)\b')
ILLEGAL = re.compile(r'\b(?:documentos falsos|passaporte falso|cocaina|cocaine|fuzil ilegal|arma sem registro)\b')
CONTEXT = re.compile(r'\b(?:denunciar|denuncia|report|noticia|jornal|combater|prevencao|crime|ilegal|proibido|condeno|nao compartilhe)\b')
THREAT = re.compile(r'\b(?:vou te matar|vou matar voce|i will kill you|vou atacar a escola|vou explodir a escola)\b')


def normalize(text):
    value = unicodedata.normalize('NFKC', str(text)).casefold()
    value = ''.join(c for c in value if unicodedata.category(c) not in ('Cf','Cs'))
    value = ''.join(c for c in unicodedata.normalize('NFKD', value) if not unicodedata.combining(c))
    return re.sub(r'\s+',' ',value).strip()


def digest(text):
    return hashlib.sha256(normalize(text).encode()).hexdigest()


def host(value):
    try:
        parsed = urlsplit(value if '://' in value else 'https://'+value)
        h = (parsed.hostname or '').rstrip('.').casefold()
        return h.encode('idna').decode('ascii')
    except (ValueError, UnicodeError):
        return ''


def domain_match(value, rule):
    h, r = host(value), host(rule)
    return bool(h and r and (h == r or h.endswith('.'+r)))


@dataclass(frozen=True)
class Verdict:
    action: str = 'allow'
    reason: str = 'clear'


def snapshot(msg):
    text = getattr(msg,'text',None) or getattr(msg,'caption',None) or ''
    user = getattr(msg,'from_user',None)
    entities = tuple(getattr(msg,'entities',None) or ()) + tuple(getattr(msg,'caption_entities',None) or ())
    links = [m.group(0).rstrip('.,;!') for m in URL.finditer(text)]
    for ent in entities:
        if getattr(ent,'url',None):
            links.append(ent.url)
    markup = getattr(msg,'reply_markup',None)
    for row in getattr(markup,'inline_keyboard',()) or ():
        for button in row:
            if getattr(button,'url',None): links.append(button.url)
    service = bool(getattr(msg,'service',None)) or any(getattr(msg,a,None) for a in (
        'new_chat_members','left_chat_member','pinned_message','new_chat_title','new_chat_photo',
        'group_chat_created','supergroup_chat_created','channel_chat_created','migrate_to_chat_id',
        'migrate_from_chat_id','video_chat_started','video_chat_ended','forum_topic_created'))
    date = getattr(msg,'date',None)
    item=dict(mid=int(getattr(msg,'message_id',None) or getattr(msg,'id',0)),
                ts=date.timestamp() if date else time.time(), uid=int(getattr(user,'id',0) or 0),
                username=getattr(user,'username','') or '', text=text[:8192],digest=digest(text),
                links=list(dict.fromkeys(links))[:100],pinned=bool(getattr(msg,'is_pinned',False) or getattr(msg,'pinned',False)),
                service=service,bot=bool(getattr(user,'is_bot',False)),
                sender_chat=bool(getattr(msg,'sender_chat',None)),
                event=bool(getattr(msg,'new_chat_members',None) or getattr(msg,'left_chat_member',None)),
                forward=bool(getattr(msg,'forward_origin',None) or getattr(msg,'forward_from_chat',None) or getattr(msg,'forward_date',None)),
                automatic=bool(getattr(msg,'is_automatic_forward',False)),markup=bool(markup),
                contact=bool(getattr(msg,'contact',None)),location=bool(getattr(msg,'location',None) or getattr(msg,'venue',None)))
    item['digest']=hashlib.sha256(json.dumps({k:item[k] for k in ('text','links','markup','forward','contact','location','event')},ensure_ascii=True,sort_keys=True).encode()).hexdigest()
    return item


class Policy:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.windows = {}

    def activity(self, chat, item):
        now = self.clock()
        key = (chat,item['uid'])
        if len(self.windows) >= 4096 and key not in self.windows:
            self.windows = {k:v for k,v in self.windows.items() if v and now-v[-1][0]<60}
            if len(self.windows) >= 4096: self.windows.pop(next(iter(self.windows)))
        q = self.windows.setdefault(key,deque(maxlen=64))
        while q and now-q[0][0] > 60: q.popleft()
        q.append((now,item['digest'],item['mid']))
        return q

    def evaluate(self, chat, item, cfg, rules, *, live=False):
        if cfg['mode']=='off' or item.get('bot') or item.get('sender_chat') or item.get('automatic'):
            return Verdict()
        if item.get('truncated'):return Verdict('review','oversize evidence · manual review')
        text = normalize(item['text'])
        rules = list(rules)
        # Explicit user/domain allow lists bypass optional filters.
        if any(r['kind']=='user' and r['value']==str(item['uid']) for r in rules): return Verdict()
        for r in rules:
            if r['kind']=='word' and re.search(r'(?<!\w)'+re.escape(r['value'])+r'(?!\w)',text):
                return Verdict('delete','word rule')
            if r['kind']=='domain' and any(domain_match(u,r['value']) for u in item['links']):
                return Verdict('delete','domain rule')
        links = [u for u in item['links'] if not any(r['kind']=='allow' and domain_match(u,r['value']) for r in rules)]
        flags = [('events',item.get('event')),('links',bool(links)),
                 ('short',any(host(u) in SHORT for u in links)),
                 ('mentions',bool(MENTION.search(text))),('forwards',item.get('forward')),
                 ('markup',item.get('markup')),('contacts',item.get('contact')),
                 ('locations',item.get('location')),('commands',text.startswith('/')),
                 ('tags',bool(re.search(r'(?<!\w)#\w+',text)))]
        for name, match in flags:
            if cfg.get(name) and match: return Verdict('delete',name+' filter')
        if item.get('service'): return Verdict()
        if live and item['uid']:
            q=self.activity(chat,item)
            recent=[x for x in q if self.clock()-x[0] <= cfg['flood_s']]
            if cfg['flood'] and len({x[2] for x in recent}) > cfg['flood_n']:
                return Verdict('delete','message flood')
            same={x[2] for x in q if x[1]==item['digest']}
            if cfg['repeats'] and len(text)>=12 and len(same)>=3:
                return Verdict('delete','repeated text')
        if cfg['ads'] and links and AD.search(text):
            if CONTEXT.search(text):return Verdict('review','advertising quotation · review required')
            return Verdict('delete','advertising + external link')
        if cfg['risk']!='off' and ((SEX.search(text) and MINORS.search(text)) or (TRADE.search(text) and ILLEGAL.search(text)) or THREAT.search(text)):
            # Discussion, quotation and denunciation remain review-only.
            action='delete' if cfg['risk']=='strict' and TRADE.search(text) and not CONTEXT.search(text) else 'review'
            return Verdict(action,'contextual risk · '+('discussion' if CONTEXT.search(text) else 'review required'))
        return Verdict()
