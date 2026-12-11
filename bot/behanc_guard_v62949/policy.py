"""Pure rules, testable without Telegram installed."""
from __future__ import annotations
from collections import OrderedDict
import re
import time

TOKEN = re.compile(r'^([/.])([a-zA-Z][a-zA-Z0-9_]{0,31})(?:@([a-zA-Z0-9_]{5,32}))?(?=\s|$)', re.ASCII)
GENERATORS = frozenset({'gen','tts','str','ney','profile','download','q'})
BAN_ACTIONS = frozenset({'ban','kick'})
TRANSPORT_MEDIA = frozenset({'sendPhoto','sendDocument','sendAudio','sendVoice','sendVideo','sendAnimation','sendVideoNote'})
TRANSPORT_REPLY = TRANSPORT_MEDIA | {'sendMessage'}
BAN_TRANSPORT = frozenset({'banChatMember','kickChatMember'})


def command_name(value):
    if not isinstance(value, str):
        return None
    match = TOKEN.match(value)
    return match.group(2).lower() if match else None


class MessageLedger:
    """Bounded, in-memory message IDs only. Keys are chat/user/topic, not text."""
    def __init__(self, clock=time.monotonic, max_replies=5000, max_jobs=2000, ttl=6 * 3600):
        self.clock = clock
        self.max_replies = max_replies
        self.max_jobs = max_jobs
        self.ttl = ttl
        self.recent = OrderedDict()
        self.jobs = OrderedDict()

    @staticmethod
    def topic(message):
        return getattr(message, 'message_thread_id', None)

    def _clean(self):
        now = self.clock()
        for store, limit in ((self.recent, self.max_replies), (self.jobs, self.max_jobs)):
            while store and (len(store) > limit or now-next(iter(store.values()))[0] > self.ttl):
                store.popitem(last=False)

    def incoming(self, message, name):
        actor = getattr(getattr(message, 'from_user', None), 'id', None)
        chat = getattr(message, 'chat_id', None)
        message_id = getattr(message, 'message_id', None)
        if not isinstance(chat, int) or not isinstance(actor, int) or not isinstance(message_id, int):
            return
        now = self.clock()
        topic = self.topic(message)
        if name:
            if name in GENERATORS:
                prior = self.recent.get((chat, actor, topic))
                target = prior[1] if prior and now-prior[0] <= self.ttl else None
                self.jobs[(chat, message_id)] = (now, actor, topic, name, target)
                self.jobs.move_to_end((chat,message_id))
        else:
            key=(chat,actor,topic)
            self.recent[key]=(now,message_id)
            self.recent.move_to_end(key)
        self._clean()

    def reply_target(self, chat, message_id, thread=None):
        rec=self.jobs.get((chat,message_id))
        if not rec or self.clock()-rec[0]>self.ttl:
            return None
        _,actor,topic,name,target=rec
        if name not in GENERATORS or topic != thread:
            return None
        return target

    def command(self, chat, message_id):
        rec=self.jobs.get((chat,message_id))
        if rec and self.clock()-rec[0] <= self.ttl:
            return rec[3]
        return None


def is_privileged_for_ban(command, actor, owner_id, actor_role, allowlisted=False):
    # Mute grants are explicitly never accepted here.
    if command not in BAN_ACTIONS or not isinstance(actor,int):
        return False
    if actor == owner_id and isinstance(owner_id,int):
        return True
    if actor_role == 'creator':
        return True
    return allowlisted and actor_role == 'administrator'
