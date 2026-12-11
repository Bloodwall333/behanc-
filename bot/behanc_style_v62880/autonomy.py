"""BEHANC Style 6.28.80.2 — live command registry, privacy-safe passive counters.

The registry is authoritative only after the bot's real Runtime.start() completes.
An installer or offline CLI must never invent a live command inventory.
"""
from __future__ import annotations
import asyncio
from collections import Counter, deque
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time

log = logging.getLogger('behanc.style80')
SCHEMA = 1
_FILENAME = 'runtime_registry.json'
_USAGE = 'usage.json'
_CMD = re.compile(r'^/([a-z0-9_]{1,32})(?:@([a-z0-9_]{5,32}))?(?:\s|$)', re.I)
_BARE = re.compile(r'^([a-z0-9_]{1,32})(?:\s|$)')


def state_root(root):
    return Path(root) / '.behanc_style_62880'


def _write_json(path: Path, data):
    folder = path.parent
    if folder.is_symlink():
        raise ValueError('State directory is a symbolic link')
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    if path.is_symlink():
        raise ValueError('State file is a symbolic link')
    fd, tmp = tempfile.mkstemp(prefix='.style80_', dir=folder)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(data, out, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _load_usage(path, bot_id):
    try:
        if path.is_symlink() or path.stat().st_size > 128_000:
            return {}
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or int(data.get('bot_id', -1)) != int(bot_id):
            return {}
        return data.get('counts', {}) if isinstance(data.get('counts'), dict) else {}
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {}


def build_snapshot(app, bot, root):
    """Build a snapshot from ACTUALLY REGISTERED PTB CommandHandlers."""
    from bot.behanc_v62862.capabilities import registered
    inventory = registered(app)
    bot_id = getattr(bot, 'id', None)
    username = getattr(bot, 'username', None)
    if not isinstance(bot_id, int) or bot_id <= 0:
        raise ValueError('Bot identity not initialized; cannot build authoritative registry')
    if not isinstance(inventory, dict) or not inventory:
        raise ValueError('No live CommandHandlers registered')
    groups = {}
    for name, handlers in inventory.items():
        if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9_]{1,32}', name):
            raise ValueError('Invalid handler name in live inventory')
        groups[name] = sorted(set(int(group) for group, _ in handlers))
    snap = {
        'schema': SCHEMA,
        'revision': '6.28.80.2',
        'created_at': int(time.time()),
        'bot_id': bot_id,
        'bot_username': str(username or ''),
        'pid': os.getpid(),
        'source': 'PTB Application.handlers after actual runtime registration',
        'registered_count': len(inventory),
        'commands': sorted(inventory),
        'groups': groups,
    }
    return snap, inventory


class PassiveObserver:
    """Aggregated command use only; no messages, identities, network calls, or moderation."""
    def __init__(self, root, registered, bot_id, bot_username):
        self.root = Path(root)
        self.commands = set(registered)
        self.bot_id = int(bot_id)
        self.username = str(bot_username or '').casefold()
        raw = _load_usage(state_root(root) / _USAGE, self.bot_id)
        self.counts = Counter({str(k): int(v) for k, v in raw.items()
                               if k in self.commands and isinstance(v, int) and 0 <= v <= 10**12})
        self.seen = set()
        self.queue = deque(maxlen=2048)
        self.unsaved = 0
        self.last_save = time.monotonic()
        self.lock = asyncio.Lock()

    def _command(self, update):
        msg = getattr(update, 'message', None)
        if getattr(update, 'edited_message', None) or not msg or not getattr(msg, 'text', None):
            return None
        text = msg.text
        m = _CMD.match(text)
        if m:
            name, mentioned_bot = m[1].lower(), (m[2] or '').casefold()
            if mentioned_bot and mentioned_bot != self.username:
                return None
            return name if name in self.commands else None
        m = _BARE.match(text)
        if m and m[1] in self.commands and '\n' not in text:
            return m[1]
        return None

    async def handle(self, update, context):
        try:
            key = int(update.update_id)
            if key in self.seen:
                return
            if len(self.queue) == self.queue.maxlen:
                self.seen.discard(self.queue.popleft())
            self.queue.append(key)
            self.seen.add(key)
            name = self._command(update)
            if name is None:
                return
            self.counts[name] += 1
            self.unsaved += 1
            now = time.monotonic()
            # Small, bounded writes: useful even in low-traffic private chats.
            if self.unsaved >= 10 or (self.unsaved and now - self.last_save >= 60):
                async with self.lock:
                    if self.unsaved:
                        data = {'schema': SCHEMA, 'bot_id': self.bot_id,
                                'updated_utc': datetime.now(timezone.utc).isoformat(),
                                'counts': dict(self.counts)}
                        await asyncio.to_thread(_write_json, state_root(self.root) / _USAGE, data)
                        self.unsaved = 0
                        self.last_save = time.monotonic()
        except Exception as exc:
            log.warning('Passive usage tracking skipped | error=%s', type(exc).__name__)


async def attach(runtime):
    """Called in existing Runtime.start() AFTER handlers are registered.

    If no bot process is running, attach cannot run. The installer will not fake
    this event, and verification will report START REQUIRED instead.
    """
    if getattr(runtime, '_behanc80_observer', None):
        return
    from telegram import Update
    from telegram.ext import TypeHandler

    app = runtime.app
    bot = getattr(runtime, 'bot', None) or app.bot
    root = Path(__file__).resolve().parents[2]
    snap, inventory = build_snapshot(app, bot, root)
    _write_json(state_root(root) / _FILENAME, snap)

    observer = PassiveObserver(root, inventory, snap['bot_id'], snap['bot_username'])
    group = min((int(group) for group in app.handlers), default=0) - 10
    app.add_handler(TypeHandler(Update, observer.handle), group=group)
    runtime._behanc80_observer = observer
    log.info('BEHANC style80.2 REGISTRY OK | registered=%d pid=%d bot=@%s observer=silent',
             len(inventory), os.getpid(), snap['bot_username'])
