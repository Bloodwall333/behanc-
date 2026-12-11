"""BEHANC philosophy, online sourced library (no generated or hard-coded quotations).

Discovery: Portuguese Wikiquote philosopher categories -> individual revisioned pages.
Quote admission: Portuguese text under sourced/verified headings, with local
bibliographic note. These are *referenced community quotations*, not independent
verification against an original edition. Source and revision always retained.

Fetches are bounded, single-threaded and cached. A failed provider never alters
existing records. Previously collected content works offline.
"""
from __future__ import annotations
# MG41_RUNTIME_SHIP: network synchronization never owns the local-selection lock.
_SYNC_LOCK = __import__("threading").Lock()

from contextlib import closing
from dataclasses import dataclass
import hashlib
import html
import json
import logging
import os
from pathlib import Path
import random
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, quote
from urllib.request import Request, build_opener, HTTPRedirectHandler

LOG = logging.getLogger('media_guard.philosophy_live')
API = 'https://pt.wikiquote.org/w/api.php'
HOST = 'pt.wikiquote.org'
SOURCE_CATEGORY = 'Categoria:Filósofos'
VERSION = '6.28.23'
MIN_LENGTH = 32
MAX_LENGTH = 560
MIN_INTERVAL = 1.3
MAX_JSON_SIZE = 3_000_000
REFRESH_SECONDS = 45 * 60
_DB_LOCK = threading.RLock()
_REFRESH_LOCK = threading.Lock()
_REFRESH_STATE = {'last': -1e12, 'thread': None, 'boot_attempt': -1e12}


class SourceUnavailable(RuntimeError):
    """No imported, cited and unused text is available."""


class RateLimited(RuntimeError):
    def __init__(self, delay=180):
        self.delay = max(60, min(86400, int(delay)))
        super().__init__('Wikimedia rate-limited; retry after cooldown')


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Record:
    author: str
    text: str
    work: str
    url: str
    revision: int
    attribution: str = 'Wikiquote (com referência)'


def db_path(data_dir):
    return Path(data_dir) / 'philosophy_v62823' / 'sources.sqlite3'


def _open(data_dir):
    p = db_path(data_dir)
    if p.parent.is_symlink() or p.is_symlink():
        raise OSError('symlink not allowed for philosophy source database')
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(p), timeout=5.0, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA busy_timeout=5000')
    c.execute('PRAGMA journal_mode=WAL')
    c.executescript('''
    CREATE TABLE IF NOT EXISTS entries(
      id INTEGER PRIMARY KEY, content_hash TEXT NOT NULL UNIQUE,
      author TEXT NOT NULL, text TEXT NOT NULL, work TEXT NOT NULL,
      source_url TEXT NOT NULL, revision INTEGER NOT NULL,
      attribution TEXT NOT NULL, imported_at INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS idx_entries_author ON entries(author);
    CREATE TABLE IF NOT EXISTS usage(
      chat_id INTEGER NOT NULL, quote_id INTEGER NOT NULL,
      used_at INTEGER NOT NULL, PRIMARY KEY(chat_id,quote_id));
    CREATE TABLE IF NOT EXISTS last_author(chat_id INTEGER PRIMARY KEY, author TEXT);
    CREATE TABLE IF NOT EXISTS categories(
      title TEXT PRIMARY KEY, depth INTEGER NOT NULL,
      done INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS pages(
      title TEXT PRIMARY KEY, done INTEGER NOT NULL DEFAULT 0,
      failed INTEGER NOT NULL DEFAULT 0,
      revision INTEGER NOT NULL DEFAULT 0, tried_at INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
    INSERT OR IGNORE INTO categories(title,depth,done)
      VALUES('Categoria:Filósofos',0,0);
    ''')
    return c


def _norm(text):
    text = unicodedata.normalize('NFKC', text)
    # Prevent control characters and bidirectional-format injection in cards.
    text = ''.join(ch for ch in text if unicodedata.category(ch) not in ('Cc', 'Cf') or ch in ('\n', '\t'))
    return re.sub(r'\s+', ' ', text).strip()


def _strip_markup(t):
    """Conservative, non-evaluating wikitext cleanup; not a full parser."""
    t = re.sub(r'<!--.*?-->', '', t, flags=re.S)
    t = re.sub(r'<ref\b[^>]*>.*?</ref\s*>', '', t, flags=re.S | re.I)
    t = re.sub(r'<ref\b[^>]*/\s*>', '', t, flags=re.I)
    # Drop templates including a few levels of nesting; never execute wikitext.
    for _ in range(8):
        newer = re.sub(r'\{\{[^{}]*\}\}', '', t)
        if newer == t:
            break
        t = newer
    # Wiki links [[A|shown]] and [[shown]]
    for _ in range(3):
        t = re.sub(r'\[\[([^\[\]]*?)\]\]', lambda m: m.group(1).rsplit('|', 1)[-1], t)
    t = re.sub(r'\[(https?://[^\s\]]+)(?:\s+([^\]]+))?\]', lambda m: m.group(2) or '', t)
    t = re.sub(r'<[^>]+>', '', t)
    t = html.unescape(t.replace("'''", '').replace("''", ''))
    t = t.strip(' \t\n\r"“”«»')
    return _norm(t)


def _heading_state(line, previous):
    heading = re.match(r'^\s*(={2,6})\s*(.*?)\s*\1\s*$', line)
    if not heading:
        return previous
    level = len(heading.group(1))
    h = _norm(_strip_markup(heading.group(2))).casefold()
    if any(x in h for x in ('sem fonte', 'sem referência', 'atribuíd', 'apócrif',
                             'falsas', 'falsa', 'duvidosa', 'incorreta',
                             'provérb', 'frases populares', 'ligações externas',
                             'ver também', 'bibliografia', 'sobre ', 'citação sobre',
                             'misattribut', 'na cultura')):
        return False
    if any(x in h for x in ('verificad', 'com fonte', 'com referência', 'em suas obras',
                             'em suas publicações', 'citações documentadas')):
        return True
    # A new top-level neutral section is independent from an earlier excluded
    # section, whereas nested subsections inherit the parent's safety state.
    return True if level == 2 else previous


def _is_source(raw):
    s = _strip_markup(raw)
    if not 8 <= len(s) <= 350:
        return False
    bad = ('carece de fontes', 'fonte necessária', 'sem fonte', 'autor desconhecido',
           'sem referências', 'desconhecida', 'atribuída sem', 'não confirmado')
    if any(x in s.casefold() for x in bad):
        return False
    # Citation must identify a work/edition/section, not simply 'see also'.
    return bool(re.search(r'[A-Za-zÀ-ÿ]{3,}', s)) and (
        any(x in s.casefold() for x in ('livro', 'capítulo', 'pág', 'p.', '§', 'obra',
                                         'volume', 'edição', 'discurso', 'meditaç',
                                         'apologia', 'ética', 'política', 'carta',
                                         'ensaio', 'diálogo', 'metafísica',
                                         'aforismo', 'fragmento', 'secção', 'seção',
                                         'verso', 'fonte:', 'fontes:', 'séc.',
                                         'isbn', 'título:'))
        or bool(re.search(r'\b\d{1,4}[.,:]\d{1,4}\b', s))
        or bool(re.search(r'(19|20)\d\d', s))
    )


def parse_quotes(wikitext, *, author, revision, url):
    """Read *top-level* sourced bullets from verified wiki sections.

    Avoids unsourced sections and sub-bullets wrongly treated as separate quotes.
    A quote is accepted only if a nearby nested citation identifies a work.
    """
    if not isinstance(wikitext, str) or len(wikitext) > 2_000_000:
        return []
    # A cited quotation can also occur under a neutral heading such as
    # 'Citações'; section-specific prohibitions always take precedence.
    verified = True
    quote_buf, citations, accepted = [], [], []
    seen = set()

    def flush():
        if not quote_buf or not citations:
            return
        content = _strip_markup(' '.join(quote_buf))
        cites = [_strip_markup(x) for x in citations if _is_source(x)]
        if not cites or not MIN_LENGTH <= len(content) <= MAX_LENGTH:
            return
        lower = content.casefold()
        if any(t in lower for t in ('citação necessária', 'sem fonte',
                                    'fonte desconhecida', 'atribuição incorreta')):
            return
        if 'https://' in content or '{{' in content or '[[' in content:
            return
        normalized = re.sub(r'\W+', '', _norm(content).casefold(), flags=re.UNICODE)
        if normalized in seen:
            return
        seen.add(normalized)
        accepted.append(Record(author=_norm(author)[:100], text=content,
                               work=cites[0][:220], url=url, revision=revision))

    for raw in wikitext.splitlines():
        if re.match(r'^\s*={2,6}', raw):
            flush()
            quote_buf, citations = [], []
            verified = _heading_state(raw, verified)
            continue
        if not verified:
            continue
        top = re.match(r'^\s*\*\s+(.+)$', raw)
        nested = re.match(r'^\s*\*{2,}\s+(.+)$', raw)
        if top:
            flush()
            quote_buf, citations = [top.group(1)], []
        elif nested and quote_buf:
            citations.append(nested.group(1))
        elif quote_buf and raw.strip() and not raw.lstrip().startswith(('{|', '|', '}}', '[[Categoria:')):
            # Wrapped continuation paragraph, not a new bullet.
            if len(quote_buf) < 6 and not raw.lstrip().startswith(('*', '#', '=')):
                quote_buf.append(raw.strip())
    flush()
    return accepted


def _to_revision(payload):
    pages = payload.get('query', {}).get('pages') or []
    if isinstance(pages, dict):
        pages = list(pages.values())
    if not pages:
        return None
    p = pages[0]
    revs = p.get('revisions') or []
    if not revs:
        return None
    rev = revs[0]
    slot = (rev.get('slots') or {}).get('main') or {}
    text = slot.get('content', rev.get('*', ''))
    rid = int(rev.get('revid', 0))
    if not isinstance(text, str) or rid < 1:
        return None
    return (p.get('title', ''), rid, text)


class WikiClient:
    def __init__(self, *, getter=None, clock=time.monotonic, sleeper=time.sleep,
                 user_agent=None, timeout=6):
        self.getter = getter
        self.clock = clock
        self.sleeper = sleeper
        self.timeout = min(9, max(2, float(timeout)))
        self.last_request = None
        self.opener = build_opener(_NoRedirect())
        self.ua = user_agent or os.environ.get('BEHANC_PHILO_USER_AGENT',
            'BEHANC-Philosophy/6.28.23 (https://t.me/sellingforBot; personal Telegram bot)')

    def query(self, **params):
        now = self.clock()
        if self.last_request is not None:
            elapsed = now - self.last_request
            if elapsed < MIN_INTERVAL:
                self.sleeper(MIN_INTERVAL - elapsed)
        self.last_request = self.clock()
        args = {'format': 'json', 'formatversion': 2, 'maxlag': 5, **params}
        url = API + '?' + urlencode(args)
        if self.getter is not None:
            data = self.getter(args)
        else:
            req = Request(url, headers={
                'User-Agent': self.ua,
                'Accept': 'application/json',
                'Accept-Encoding': 'identity',
            })
            try:
                with self.opener.open(req, timeout=self.timeout) as response:
                    if int(response.status) != 200:
                        raise SourceUnavailable('Wikiquote returned non-200 response')
                    raw = response.read(MAX_JSON_SIZE + 1)
            except HTTPError as err:
                if err.code in (429, 503):
                    value = err.headers.get('Retry-After', '180')
                    try:
                        seconds = int(value)
                    except ValueError:
                        seconds = 180
                    raise RateLimited(seconds) from err
                raise SourceUnavailable(f'Wikiquote HTTP {err.code}') from err
            except (URLError, TimeoutError, OSError) as err:
                raise SourceUnavailable(f'Wikiquote network failure: {type(err).__name__}') from err
            if len(raw) > MAX_JSON_SIZE:
                raise SourceUnavailable('Wikiquote response too large')
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeError) as err:
                raise SourceUnavailable('Wikiquote invalid JSON') from err
        if not isinstance(data, dict):
            raise SourceUnavailable('Wikiquote unexpected response')
        if data.get('error'):
            e = data['error']
            if e.get('code') in ('maxlag', 'ratelimited'):
                raise RateLimited(180)
            raise SourceUnavailable('Wikiquote API error: '+str(e.get('code', 'unknown')))
        return data

    def category(self, category, cont=None):
        params = dict(action='query', list='categorymembers', cmtitle=category,
                      cmtype='page|subcat', cmlimit='max')
        if cont:
            params['cmcontinue'] = cont
        data = self.query(**params)
        members = data.get('query', {}).get('categorymembers') or []
        next_cont = (data.get('continue') or {}).get('cmcontinue')
        return members, next_cont

    def page(self, title):
        data = self.query(action='query', prop='revisions', titles=title,
                          rvprop='ids|content', rvslots='main', rvlimit='1', redirects='1')
        return _to_revision(data)


def _cooldown(con):
    row = con.execute("SELECT v FROM meta WHERE k='cooldown_until'").fetchone()
    return float(row['v']) if row else 0.0


def _set_cooldown(con, until):
    con.execute("INSERT INTO meta(k,v) VALUES('cooldown_until',?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(float(until)),))


def _import(con, items):
    now = int(time.time())
    written = 0
    con.execute('BEGIN IMMEDIATE')
    try:
        for item in items:
            hash_ = hashlib.sha256(_norm(item.text).casefold().encode('utf-8')).hexdigest()
            cur = con.execute('INSERT OR IGNORE INTO entries '
                '(content_hash,author,text,work,source_url,revision,attribution,imported_at) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (hash_, item.author, item.text, item.work, item.url,
                 item.revision, item.attribution, now))
            written += int(cur.rowcount > 0)
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return written


def sync(data_dir, *, pages=8, categories=3, client=None, deadline=None):
    """Incrementally discovers philosophers & fetches verified Wikiquote sections.

    No concurrency, no uncached bulk downloads, no prewritten quote strings.
    Return numeric diagnostic summary; network errors leave cached records safe.
    """
    client = client or WikiClient()
    max_pages = min(200, max(0, int(pages)))
    max_cats = min(20, max(0, int(categories)))
    counts = {'pages': 0, 'categories': 0, 'authors_added': 0,
              'quotes_added': 0, 'errors': 0, 'rate_limited': False}
    with _SYNC_LOCK:
        with closing(_open(data_dir)) as con:
            if _cooldown(con) > time.time():
                counts['cooldown_seconds'] = round(_cooldown(con) - time.time())
                return counts
            for _ in range(max_cats):
                if deadline and time.monotonic() >= deadline:
                    break
                row = con.execute('SELECT title,depth FROM categories WHERE done=0 ORDER BY depth,title LIMIT 1').fetchone()
                if row is None:
                    break
                title, depth = row['title'], int(row['depth'])
                try:
                    cont = None
                    while True:
                        members, cont = client.category(title, cont)
                        # Do not explode into unrelated Wikipedia categories.
                        pages_ = [m['title'] for m in members if m.get('ns') == 0
                                  and m.get('title') and ':' not in m['title']]
                        secrets.SystemRandom().shuffle(pages_)
                        for page in pages_:
                            cursor = con.execute('INSERT OR IGNORE INTO pages(title) VALUES(?)', (page,))
                            counts['authors_added'] += int(cursor.rowcount > 0)
                        if depth < 2:
                            for m in members:
                                if m.get('ns') == 14 and re.match(r'^Categoria:Fil[oó]sof', m.get('title', ''), re.I):
                                    con.execute('INSERT OR IGNORE INTO categories(title,depth) VALUES(?,?)',
                                                (m['title'], depth+1))
                        con.commit()
                        if not cont or (deadline and time.monotonic() >= deadline):
                            break
                    if cont:
                        # Repeat next time, may be a large category; insertion is idempotent.
                        break
                    con.execute('UPDATE categories SET done=1 WHERE title=?', (title,))
                    counts['categories'] += 1
                except RateLimited as e:
                    _set_cooldown(con, time.time() + e.delay)
                    counts['rate_limited'] = True
                    return counts
                except (SourceUnavailable, ValueError, sqlite3.Error) as e:
                    LOG.warning('Wikiquote category unavailable %s: %s', title, type(e).__name__)
                    counts['errors'] += 1
                    break
            for _ in range(max_pages):
                if deadline and time.monotonic() >= deadline:
                    break
                row = con.execute('SELECT title,failed FROM pages WHERE done=0 AND failed<3 '
                                  'ORDER BY RANDOM() LIMIT 1').fetchone()
                if row is None:
                    break
                title = row['title']
                try:
                    page = client.page(title)
                    if page:
                        author, rev, wikitext = page
                        url = 'https://pt.wikiquote.org/w/index.php?' + urlencode(
                            {'title': author, 'oldid': str(rev)})
                        items = parse_quotes(wikitext, author=author, revision=rev, url=url)
                        counts['quotes_added'] += _import(con, items)
                        con.execute('UPDATE pages SET done=1,failed=0,revision=?,tried_at=? WHERE title=?',
                                    (rev, int(time.time()), title))
                    else:
                        con.execute('UPDATE pages SET done=1,tried_at=? WHERE title=?', (int(time.time()), title))
                    counts['pages'] += 1
                except RateLimited as e:
                    _set_cooldown(con, time.time() + e.delay)
                    counts['rate_limited'] = True
                    break
                except (SourceUnavailable, ValueError, sqlite3.Error) as e:
                    con.execute('UPDATE pages SET failed=failed+1,tried_at=? WHERE title=?',
                                (int(time.time()), title))
                    LOG.warning('Wikiquote page unavailable %s: %s', title, type(e).__name__)
                    counts['errors'] += 1
            con.commit()
    return counts


def _one(data_dir, chat_id, seen=()):
    with _DB_LOCK:
        with closing(_open(data_dir)) as con:
            con.execute('BEGIN IMMEDIATE')
            try:
                last = con.execute('SELECT author FROM last_author WHERE chat_id=?', (int(chat_id),)).fetchone()
                previous = last['author'] if last else ''
                # A quote can be consumed once per group; do not rewind usage upon exhaustion.
                candidates = con.execute('''
                    SELECT e.id,e.author,e.text,e.work,e.source_url,e.revision,e.content_hash,e.attribution
                    FROM entries e LEFT JOIN usage u ON u.quote_id=e.id AND u.chat_id=?
                    WHERE u.quote_id IS NULL
                    ORDER BY CASE WHEN e.author=? THEN 1 ELSE 0 END,RANDOM()
                    LIMIT 30
                    ''', (int(chat_id), previous)).fetchall()
                blocked = set(seen or ())
                choice = next((v for v in candidates if v['content_hash'] not in blocked), None)
                if choice is None:
                    con.commit()
                    return None
                now = int(time.time())
                con.execute('INSERT INTO usage(chat_id,quote_id,used_at) VALUES(?,?,?)',
                            (int(chat_id), int(choice['id']), now))
                con.execute('INSERT INTO last_author(chat_id,author) VALUES(?,?) '
                            'ON CONFLICT(chat_id) DO UPDATE SET author=excluded.author',
                            (int(chat_id), choice['author']))
                con.commit()
                return {'author': choice['author'], 'text': choice['text'],
                        'reference': choice['work'], 'url': choice['source_url'],
                        'kind': 'referência na Wikiquote',
                        'key': choice['content_hash'], 'revision': int(choice['revision']),
                        'attribution': choice['attribution']}
            except BaseException:
                con.rollback()
                raise


def _maybe_background(data_dir):
    now = time.monotonic()
    with _REFRESH_LOCK:
        t = _REFRESH_STATE['thread']
        if t is not None and t.is_alive():
            return
        if now - _REFRESH_STATE['last'] < REFRESH_SECONDS:
            return
        _REFRESH_STATE['last'] = now
        t = threading.Thread(target=_refresh_job, args=(str(data_dir),),
                             name='mg-philosophy-quote-refresh', daemon=True)
        _REFRESH_STATE['thread'] = t
        t.start()


def _refresh_job(data_dir):
    try:
        # Offline retries are rate-limited by a large local cooldown.
        result = sync(data_dir, pages=3, categories=1,
                      deadline=time.monotonic()+25)
        if result.get('errors'):
            with _REFRESH_LOCK:
                _REFRESH_STATE['last'] = time.monotonic()
        LOG.info('Philosophy library refresh: %s', result)
    except Exception as exc:
        LOG.warning('Philosophy refresh failed safely: %s', type(exc).__name__)


def choose_quote(recent=(), rng=None, *, data_dir=None, chat_id=None):
    if data_dir is None or chat_id is None:
        raise SourceUnavailable('Source library requires data directory and chat id')
    item = _one(data_dir, chat_id, seen=recent)
    # Existing bounded importer, cooldown and cited-source validation.
    # Empty library warms in background instead of blocking a request.
    _maybe_background(data_dir)
    if item is not None:
        return item
    raise SourceUnavailable('No sourced philosophy available; background refresh scheduled.')


def stats(data_dir, chat_id=None):
    with closing(_open(data_dir)) as con:
        summary = {
            'quotes': con.execute('SELECT COUNT(*) FROM entries').fetchone()[0],
            'authors': con.execute('SELECT COUNT(DISTINCT author) FROM entries').fetchone()[0],
            'pages': con.execute('SELECT COUNT(*) FROM pages').fetchone()[0],
            'pages_done': con.execute('SELECT COUNT(*) FROM pages WHERE done=1').fetchone()[0],
            'categories_done': con.execute('SELECT COUNT(*) FROM categories WHERE done=1').fetchone()[0],
            'categories_total': con.execute('SELECT COUNT(*) FROM categories').fetchone()[0],
            'cooldown_seconds': max(0, int(_cooldown(con) - time.time())),
        }
        if chat_id is not None:
            summary['group_used'] = con.execute('SELECT COUNT(*) FROM usage WHERE chat_id=?',
                                                (int(chat_id),)).fetchone()[0]
        return summary


def recent_sources(data_dir, limit=5):
    with closing(_open(data_dir)) as con:
        return [dict(x) for x in con.execute('SELECT author,work,source_url,revision '
                'FROM entries ORDER BY id DESC LIMIT ?', (min(50,max(1,int(limit))),))]

# MG561_PHILOSOPHY_SOURCE_FALLBACK: preserve original source selection and exceptions.
from functools import wraps as _mg561_wraps
from inspect import signature as _mg561_signature
_mg561_original_choose_quote = choose_quote

@_mg561_wraps(_mg561_original_choose_quote)
def choose_quote(*args, **kwargs):
    try:
        return _mg561_original_choose_quote(*args, **kwargs)
    except SourceUnavailable as _mg561_source_error:
        # Preserve all normal logic and only recover source exhaustion.
        try:
            _mg561_args = _mg561_signature(_mg561_original_choose_quote).bind_partial(*args, **kwargs)
            _mg561_data_dir = _mg561_args.arguments.get('data_dir')
            _mg561_chat_id = _mg561_args.arguments.get('chat_id')
            _mg561_recent = _mg561_args.arguments.get('recent') or ()
            if _mg561_data_dir is None or _mg561_chat_id is None:
                raise _mg561_source_error
            from .philosophy_recovery_v628561 import recycle_sourced_quote as _mg561_recycle
            _mg561_quote = _mg561_recycle(_mg561_data_dir, _mg561_chat_id, recent=_mg561_recent)
        except Exception as _mg561_fallback_error:
            if _mg561_fallback_error is not _mg561_source_error:
                import logging as _mg561_logging
                _mg561_logging.getLogger('media_guard.philosophy_recovery').warning(
                    'MG561 SOURCE | fallback_error=%s', type(_mg561_fallback_error).__name__)
            raise _mg561_source_error from None
        if _mg561_quote is None:
            raise _mg561_source_error
        return _mg561_quote
