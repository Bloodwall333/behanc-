"""Telegraph catalog publisher. No bot token, database write or mass request."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.request import Request, urlopen
from urllib.parse import urlencode

API = 'https://api.telegra.ph/'
MAX_CONTENT_BYTES = 60 * 1024

class TelegraphUnavailable(Exception):
    pass

def api_call(method, form, timeout=7):
    payload = urlencode(form).encode('utf-8')
    req = Request(API + method, data=payload, headers={
        'User-Agent': 'BEHANC-VisualCatalog/6.28.79 (Telegram bot help)',
        'Content-Type': 'application/x-www-form-urlencoded',
    }, method='POST')
    try:
        with urlopen(req, timeout=timeout) as response:
            obj = json.loads(response.read(131072).decode('utf-8'))
    except Exception as exc:
        raise TelegraphUnavailable(type(exc).__name__) from exc
    if not obj.get('ok') or not isinstance(obj.get('result'), dict):
        raise TelegraphUnavailable('Telegraph rejected request')
    return obj['result']

def valid_url(url):
    return isinstance(url, str) and url.startswith('https://telegra.ph/') and len(url) < 512

def node(tag, *children):
    return {'tag': tag, 'children': list(children)}

def catalog_nodes(sections, count):
    # BEHANC_STYLE80_62880 | Text layout only. Telegraph supports semantic blocks, not CSS.
    items = [node('h3', 'Behanc'),
             node('p', 'Biblioteca de funções'),
             node('p', f'{count} comandos disponíveis neste contexto. Acesso condicionado às permissões.'),
             node('p', 'Use /comando ou o nome sem barra quando esse atalho estiver habilitado.')]
    for title, commands in sections:
        if not commands:
            continue
        items.append(node('h4', title))
        for cmd, description in commands:
            items.append(node('p', node('strong', '/' + cmd), '  ' + str(description)[:180]))
    items.append(node('p', 'Behanc · Catálogo atualizado conforme os módulos realmente registrados.'))
    if len(json.dumps(items, ensure_ascii=False).encode('utf-8')) > MAX_CONTENT_BYTES:
        raise TelegraphUnavailable('Catalog exceeds Telegraph size limit')
    return items

def _read_state(path):
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        if path.stat().st_size > 131072:
            return {}
        data = json.loads(path.read_text('utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def _write_state(path, data):
    import tempfile
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, temp = tempfile.mkstemp(prefix='.telegraph_', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

def publish_sync(root, sections, role='public'):
    """Publish on content change only. Returns URL or raises; never logs tokens."""
    root = Path(root).resolve()
    state_path = root / '.behanc_style_62879' / 'telegraph.json'
    state = _read_state(state_path)
    count = sum(len(rows) for _, rows in sections)
    nodes = catalog_nodes(sections, count)
    content = json.dumps(nodes, ensure_ascii=False, separators=(',', ':'))
    signature = hashlib.sha256(content.encode()).hexdigest()
    current = state.get('pages', {}).get(role, {})
    if current.get('signature') == signature and valid_url(current.get('url')):
        return current['url']
    token = state.get('access_token')
    if not token:
        account = api_call('createAccount', {'short_name':'behanc_catalog', 'author_name':'BEHANC'})
        token = account.get('access_token')
        if not isinstance(token, str) or len(token) < 16:
            raise TelegraphUnavailable('Telegraph token unavailable')
        state['access_token'] = token
        # Persist account before page creation; avoids creating accounts repeatedly.
        _write_state(state_path, state)
    title = 'BEHANC | Comandos' + (' | ' + role if role != 'public' else '')
    form = {'access_token':token, 'title': title, 'author_name':'BEHANC', 'content':content, 'return_content':'false'}
    if current.get('path') and isinstance(current['path'], str) and '/' not in current['path']:
        try:
            result = api_call('editPage/' + current['path'], form)
        except TelegraphUnavailable:
            result = api_call('createPage', form)
    else:
        result = api_call('createPage', form)
    url = result.get('url')
    if not valid_url(url):
        raise TelegraphUnavailable('Invalid page URL')
    state.setdefault('pages', {})[role] = {'url':url, 'path':result.get('path'), 'signature':signature, 'updated_at':int(time.time())}
    _write_state(state_path, state)
    return url

_locks = {}
async def publish(root, sections, role='public'):
    root_id = str(Path(root).resolve())
    key = (root_id, role)
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    async with lock:
        return await asyncio.wait_for(asyncio.to_thread(publish_sync, root, sections, role), timeout=13)
