"""Lightweight user-message admission rules before durable event deduplication."""
import re
import unicodedata
import hashlib


def normalize(value: str) -> str:
    value = unicodedata.normalize('NFKC', value or '').casefold()
    return ' '.join(re.sub(r'\s+', ' ', value).split())[:1024]


def signature(message) -> str:
    text = normalize(message.text or message.caption or '')
    kind = ('photo' if message.photo else 'video' if message.video else
            'document' if message.document else 'audio' if message.audio else
            'voice' if message.voice else 'animation' if message.animation else
            'sticker' if message.sticker else 'text')
    if kind != 'text':
        ident = (message.photo[-1].file_unique_id if message.photo else
                 getattr(getattr(message, kind, None), 'file_unique_id', '') or '')
        text = kind + ':' + ident + ':' + text
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def eligible(message) -> bool:
    if not message or not message.from_user or message.from_user.is_bot:
        return False
    if getattr(message, 'new_chat_members', None) or getattr(message, 'left_chat_member', None):
        return False
    if getattr(message, 'migrate_to_chat_id', None) or getattr(message, 'migrate_from_chat_id', None):
        return False
    if getattr(message, 'forward_origin', None):
        return False
    text = normalize(message.text or message.caption or '')
    if text.startswith('/') or text.startswith('!') or text.startswith('.'):
        return False
    if len(text) >= 3 and len(set(text.replace(' ', ''))) >= 2:
        return True
    return bool(message.photo or message.video or message.document or message.voice or
                message.audio or message.animation)
