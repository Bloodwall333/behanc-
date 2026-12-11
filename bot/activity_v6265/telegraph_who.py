"""/who Telegraph publisher. Separate image/figcaption in a real Telegraph page.

Never embeds Telegram tokens, usernames in URLs, or fetches untrusted assets.
Every POST is attempted only once: a timeout can mean the page was created.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

import httpx

LOG = logging.getLogger('media_guard.who_telegraph')
API = 'https://api.telegra.ph'
_ACCOUNT_LOCK = asyncio.Lock()


def clean(value, limit=140):
    return ''.join(c for c in str(value) if c.isprintable() and c not in '\r\n\t').strip()[:limit]


def figure_nodes(*, ident, name, artwork, power, tier, chance, trainer):
    uri = urlsplit(artwork)
    if (uri.scheme != 'https' or (uri.hostname or '').lower() != 'raw.githubusercontent.com'
            or not uri.path.startswith('/PokeAPI/sprites/master/sprites/pokemon/')
            or not uri.path.endswith('.png')):
        raise ValueError('Unsupported official Pokémon image')
    info = [f'pokémon #{int(ident):04d} · {clean(name).lower()}']
    if power is not None:
        info.append(f'power: {int(power)} base stats')
    else:
        info.append('power: unavailable')
    info.extend((f'rarity: {clean(tier).lower()}',
                 f'draw chance: {int(chance)}% · media guard game',
                 f'trainer: {clean(trainer).lower()}'))
    children = []
    for idx, line in enumerate(info):
        if idx:
            children.append({'tag': 'br'})
        children.append(line)
    return [{'tag': 'figure', 'children': [
        {'tag': 'img', 'attrs': {'src': artwork}},
        {'tag': 'figcaption', 'children': children}
    ]}]


def _atomic_secret(path: Path, token: str):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.who_', dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            json.dump({'access_token': token}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


async def _request(client: httpx.AsyncClient, method: str, payload: dict):
    response = await client.post(f'{API}/{method}', data=payload)
    response.raise_for_status()
    if len(response.content) > 120_000:
        raise ValueError('Unexpected Telegraph API payload size')
    obj = response.json()
    if not isinstance(obj, dict) or obj.get('ok') is not True or not isinstance(obj.get('result'), dict):
        raise RuntimeError('Telegraph API declined the publication')
    return obj['result']


async def _account(client, data_dir):
    value = os.environ.get('TELEGRAPH_ACCESS_TOKEN', '').strip()
    if value:
        return value
    path = Path(data_dir) / 'telegraph' / 'who_account.json'
    async with _ACCOUNT_LOCK:
        if path.is_file() and not path.is_symlink():
            try:
                obj = json.loads(path.read_text('utf-8'))
                token = obj.get('access_token', '')
                if isinstance(token, str) and 10 < len(token) < 512:
                    return token
            except (ValueError, OSError):
                pass
        created = await _request(client, 'createAccount', {
            'short_name': 'MediaGuard', 'author_name': 'media guard'})
        token = created.get('access_token')
        if not isinstance(token, str) or not 10 < len(token) < 512:
            raise ValueError('Telegraph account token missing')
        await asyncio.to_thread(_atomic_secret, path, token)
        return token


async def create_who_page(data_dir, *, ident, name, artwork, power, tier, chance, trainer):
    content = figure_nodes(ident=ident, name=name, artwork=artwork, power=power,
                           tier=tier, chance=chance, trainer=trainer)
    title = f'{clean(name, 80).lower()} · #{int(ident):04d}'
    timeout = httpx.Timeout(connect=5.0, read=9.0, write=5.0, pool=4.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                 headers={'User-Agent': 'MediaGuard/6.26.9'}) as client:
        token = await _account(client, data_dir)
        page = await _request(client, 'createPage', {
            'access_token': token,
            'title': title,
            'author_name': 'media guard',
            'content': json.dumps(content, ensure_ascii=False, separators=(',', ':')),
            'return_content': 'false',
        })
    link = str(page.get('url') or '')
    uri = urlsplit(link)
    if uri.scheme != 'https' or uri.hostname != 'telegra.ph' or not uri.path.startswith('/'):
        raise ValueError('Unexpected Telegraph page URL')
    return link
