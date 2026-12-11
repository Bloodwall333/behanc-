"""Ephemeral public-MEGA folder picker for a single Telegram group.

No share key is embedded in callback_data. Browser state stays in process memory;
links are never written to a database, log or the Telegram button payload.
"""
from __future__ import annotations

from dataclasses import dataclass
import secrets
import time
from collections import Counter

_MEDIA = ('.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi', '.ts',
          '.jpg', '.jpeg', '.png', '.webp', '.gif')
PAGE_SIZE = 7
MAX_NODES = 1500
TTL_SECONDS = 900


@dataclass
class BrowserSession:
    token: str
    url: str
    group: int
    creator: int
    expires: float
    nodes: list[dict]
    children: dict[int, list[int]]
    parent: dict[int, int | None]
    root: int

    def descendants(self, node: int):
        stack = list(reversed(self.children.get(node, [])))
        while stack:
            index = stack.pop()
            yield index
            stack.extend(reversed(self.children.get(index, [])))

    def count(self, node: int, recursive: bool):
        positions = self.descendants(node) if recursive else self.children.get(node, ())
        return sum(1 for ix in positions if self.nodes[ix]['type'] == 'file'
                   and self.nodes[ix]['name'].lower().endswith(_MEDIA))

    def has_subfolders(self, node: int) -> bool:
        if not 0 <= node < len(self.nodes) or self.nodes[node]['type'] != 'folder':
            return False
        return any(self.nodes[ix]['type'] == 'folder' for ix in self.children.get(node, ()))

    def leaf_playback(self, node: int):
        """Return an exact non-recursive selection for a playable leaf folder."""
        if self.has_subfolders(node) or not self.count(node, False):
            return None
        return self.selection(node, 'here')

    def selection(self, node: int, scope: str):
        if not 0 <= node < len(self.nodes):
            raise ValueError('Folder selection expired or invalid.')
        entry = self.nodes[node]
        if scope == 'one':
            if entry['type'] != 'file':
                raise ValueError('Select a media file.')
            return {'file_id': entry['id'], 'allow_photos': True}
        if entry['type'] != 'folder' or scope not in ('here', 'all'):
            raise ValueError('Invalid folder playback mode.')
        recursive = scope == 'all'
        if not self.count(node, recursive):
            raise ValueError('This folder contains no supported media in the selected scope.')
        return {'folder_id': entry['id'], 'recursive': recursive, 'allow_photos': True}

    def display(self, node: int, page: int = 0):
        if not 0 <= node < len(self.nodes) or self.nodes[node]['type'] != 'folder':
            raise ValueError('Folder not found in this selection.')
        siblings = self.children.get(node, [])
        total_pages = max(1, (len(siblings) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(int(page), total_pages - 1))
        current = self.nodes[node]
        path_parts = [current['name']]
        parent = self.parent.get(node)
        while parent is not None and len(path_parts) < 6:
            path_parts.insert(0, self.nodes[parent]['name'])
            parent = self.parent.get(parent)
        text = ('SCREEN | MEGA BROWSER\n'
                f'Location: {" / ".join(path_parts)[-300:]}\n'
                f'Entries: {len(siblings)} | Page: {page+1}/{total_pages}\n'
                f'Files here: {self.count(node, False)} | With subfolders: {self.count(node, True)}\n'
                'Choose a folder, one file, or a playback scope.')
        keys = [self.nodes[index]['name'].casefold() for index in siblings]
        duplicates = Counter(keys)
        seen = Counter()
        rows = []
        for ix in siblings[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            entry = self.nodes[ix]
            name = entry['name']
            seen[name.casefold()] += 1  # overridden for global sibling position below
            if duplicates[name.casefold()] > 1:
                serial = sum(1 for other in siblings[:siblings.index(ix)+1]
                             if self.nodes[other]['name'].casefold() == name.casefold())
                name = f'{name} ({serial})'
            prefix = ('[PLAY] ' if entry['type'] == 'folder' and self.leaf_playback(ix)
                      else '[DIR] ' if entry['type'] == 'folder' else '[FILE] ')
            action = 'o' if entry['type'] == 'folder' else 'f'
            # Each Telegram keyboard row contains BUTTON PAIRS, not two
            # bare strings. The old shape hid folder buttons and triggered
            # 'too many values to unpack' in older menu renderers.
            rows.append([((prefix + name)[:59], f'mb:{self.token}:{action}:{ix}')])
        if self.count(node, False):
            rows.append([('PLAY FILES HERE', f'mb:{self.token}:h:{node}')])
        if self.count(node, True):
            rows.append([('PLAY INCLUDING SUBFOLDERS', f'mb:{self.token}:a:{node}')])
        nav = []
        if page:
            nav.append(('PREV', f'mb:{self.token}:p:{node}:{page-1}'))
        if page + 1 < total_pages:
            nav.append(('NEXT', f'mb:{self.token}:p:{node}:{page+1}'))
        if nav:
            rows.append(nav)
        if self.parent[node] is not None:
            rows.append([('BACK', f'mb:{self.token}:o:{self.parent[node]}')])
        rows.append([('CANCEL', f'mb:{self.token}:x:0')])
        return text, rows


class MegaBrowser:
    def __init__(self, ttl=TTL_SECONDS):
        self._sessions: dict[str, BrowserSession] = {}
        self.ttl = int(ttl)

    def _prune(self):
        now = time.monotonic()
        for token, session in list(self._sessions.items()):
            if session.expires < now:
                del self._sessions[token]
        while len(self._sessions) >= 40:
            del self._sessions[next(iter(self._sessions))]

    def create(self, *, url, chat_id, user_id, tree):
        self._prune()
        entries = tree.get('nodes') if isinstance(tree, dict) else None
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_NODES:
            raise ValueError('MEGA folder catalogue is missing or too large.')
        indexes = {}
        nodes = []
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict) or not isinstance(entry.get('id'), str):
                raise ValueError('MEGA returned an invalid folder entry.')
            if entry['id'] in indexes:
                raise ValueError('MEGA returned duplicate folder identifiers.')
            kind = entry.get('type')
            if kind not in ('folder', 'file'):
                raise ValueError('MEGA returned an invalid entry type.')
            name = str(entry.get('name') or ('Folder' if kind == 'folder' else 'Unnamed media'))[:160]
            indexes[entry['id']] = i
            nodes.append({'id': entry['id'], 'name': name, 'type': kind})
        children = {i: [] for i in range(len(nodes))}
        parent = {}
        roots = []
        for i, entry in enumerate(entries):
            p = entry.get('parent')
            if p is None:
                roots.append(i)
                parent[i] = None
                continue
            if p not in indexes or indexes[p] >= i:
                raise ValueError('MEGA folder hierarchy contains invalid references.')
            pix = indexes[p]
            if nodes[pix]['type'] != 'folder':
                raise ValueError('A file cannot contain a subfolder.')
            children[pix].append(i)
            parent[i] = pix
        if len(roots) != 1 or nodes[roots[0]]['type'] != 'folder':
            raise ValueError('MEGA folder root is not available.')
        token = secrets.token_urlsafe(6).replace('-', 'a').replace('_', 'b')
        session = BrowserSession(token, url, int(chat_id), int(user_id),
                                 time.monotonic() + self.ttl, nodes, children, parent, roots[0])
        self._sessions[token] = session
        return session

    def get(self, token, chat_id):
        self._prune()
        session = self._sessions.get(token)
        if session is None or session.group != int(chat_id):
            raise ValueError('MEGA selection expired. Send /screen with the URL again.')
        return session

    def close(self, token):
        self._sessions.pop(token, None)
