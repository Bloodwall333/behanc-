"""The single hook on Bot._do_post. Features register small filters here instead of
each stacking their own wrapper on the class.

before(endpoint, data) -> data     may be sync or async, may raise to veto the request
failed(endpoint, data, exc)        sync, called for every non-cancellation failure
after(endpoint, data, result)      sync, called after every successful request
Filters run in ascending priority; only requests made by the owning bot are touched.
"""
from __future__ import annotations
import functools
import inspect

_state = {}


class Transport:
    def __init__(self, bot):
        self.bot = bot
        self.cls = type(bot)
        self.before, self.failed, self.after = [], [], []
        self.original = self.wrapped = None

    @staticmethod
    def _add(rows, priority, fn):
        rows.append((priority, fn))
        rows.sort(key=lambda row: row[0])

    def on_before(self, fn, priority=50):
        self._add(self.before, priority, fn)

    def on_failed(self, fn, priority=50):
        self._add(self.failed, priority, fn)

    def on_after(self, fn, priority=50):
        self._add(self.after, priority, fn)

    def install(self):
        cls, original, owner = self.cls, self.cls._do_post, self
        if not {'endpoint', 'data'}.issubset(inspect.signature(original).parameters):
            raise RuntimeError('unsupported telegram transport interface')
        self.original = original

        @functools.wraps(original)
        async def post(bot, endpoint, data, *args, **kwargs):
            if bot is not owner.bot:
                return await original(bot, endpoint, data, *args, **kwargs)
            _keep_reply_optional(data)
            for _, fn in tuple(owner.before):
                data = fn(endpoint, data)
                if inspect.isawaitable(data):
                    data = await data
            try:
                result = await original(bot, endpoint, data, *args, **kwargs)
            except Exception as exc:
                for _, fn in tuple(owner.failed):
                    fn(endpoint, data, exc)
                raise
            for _, fn in tuple(owner.after):
                fn(endpoint, data, result)
            return result

        self.wrapped = post
        cls._do_post = post

    def remove(self):
        if self.wrapped is not None and self.cls._do_post is self.wrapped:
            self.cls._do_post = self.original
        self.wrapped = None
        _state.pop(id(self.bot), None)


def get(bot):
    """The one Transport for this bot, installed on first use."""
    current = _state.get(id(bot))
    if current is None or current.wrapped is None:
        current = Transport(bot)
        current.install()
        _state[id(bot)] = current
    return current


def _keep_reply_optional(data):
    """A reply must never fail because the user's message is gone (deleted command,
    auto-clean): Telegram then answers 'Message to be replied not found'."""
    if not isinstance(data, dict):
        return
    rp = data.get('reply_parameters')
    if rp is None:
        return
    if isinstance(rp, dict):
        rp.setdefault('allow_sending_without_reply', True)
    elif getattr(rp, 'allow_sending_without_reply', None) in (None, False) or type(getattr(rp, 'allow_sending_without_reply', None)).__name__ == 'DefaultValue':
        try:
            from telegram import ReplyParameters
            data['reply_parameters'] = ReplyParameters(
                message_id=rp.message_id, chat_id=getattr(rp, 'chat_id', None),
                allow_sending_without_reply=True, quote=getattr(rp, 'quote', None),
                quote_parse_mode=getattr(rp, 'quote_parse_mode', None),
                quote_entities=getattr(rp, 'quote_entities', None),
                quote_position=getattr(rp, 'quote_position', None))
        except Exception:
            pass

