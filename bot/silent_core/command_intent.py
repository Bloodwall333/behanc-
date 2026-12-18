"""BEHANC v6.29.46: strict / or . prefix for explicit command handlers.

The gate NEVER consumes an update and does not interfere with passive message
observers, statistics, moderation, automatic transcription or mentioned AI.
It operates only on known command-only handlers. Unknown dispatchers are logged,
not blindly patched.
"""
from __future__ import annotations

import functools
import inspect
import logging
import re
import weakref
from telegram.ext import CommandHandler, MessageHandler, PrefixHandler

LOG = logging.getLogger('behanc.command_prefix')
MARK = '__behanc_prefix_only_62939__'
NAME_RE = re.compile(r'^[/.][a-z][a-z0-9_]{0,31}(?:@[a-z][a-z0-9_]{4,31})?(?:\s|$)',re.I)
_INSTALLED = weakref.WeakSet()
COMMAND_NAMES = frozenset(('command','command_router','dispatch_command','handle_command',
                           'bare','bare_command','command_handler','cmd_who',
                           'who','_who','cmd_play','cmd_find','cmd_tap',
                           'chess','_chess','handle_chess','chess_command',
                           'who_command','play_command','find_command','tap_command'))


def explicit_prefix(update):
    msg=getattr(update,'effective_message',None)
    raw=getattr(msg,'text',None)
    return isinstance(raw,str) and NAME_RE.match(raw) is not None


def is_command_callback(cb):
    fn=getattr(cb,'__func__',cb)
    name=getattr(fn,'__name__','').lower()
    if name in COMMAND_NAMES or name.startswith('cmd_') or name.startswith('command_'):
        return True
    qual=getattr(fn,'__qualname__','').lower()
    if qual.endswith(('.cmd','.command','.bare','.who','.chess')):
        return True
    # Never classify a generic 'dispatch' used by the cognitive/moderation router
    # as a command without a command-specific owning class.
    cls = qual.rsplit('.', 2)[-2] if '.' in qual else ''
    return name in ('dispatch','handle','route','process') and (
        'command' in cls or 'bare' in cls or 'cmdrouter' in cls)



def _strip_for_legacy(update):
    """Present a bare command to old bare-only callbacks without mutating Update."""
    msg=getattr(update,'effective_message',None)
    raw=getattr(msg,'text',None)
    if not isinstance(raw,str) or raw[:1] not in ('/','.'):
        return update
    class MessageView:
        def __init__(self,message):
            self._message=message
            self.text=raw[1:]
        def __getattr__(self,name): return getattr(self._message,name)
    view=MessageView(msg)
    class UpdateView:
        def __init__(self,old): self._old=old
        @property
        def effective_message(self): return view
        @property
        def message(self):
            return view if getattr(self._old,'message',None) is msg else getattr(self._old,'message',None)
        @property
        def edited_message(self):
            return view if getattr(self._old,'edited_message',None) is msg else getattr(self._old,'edited_message',None)
        def __getattr__(self,name): return getattr(self._old,name)
    return UpdateView(update)


def _wrap_cb(handler):
    original=getattr(handler,'callback',None)
    if original is None or getattr(original,MARK,False):
        return False
    old_filter=getattr(handler,'filters',None)
    if old_filter is None: return False
    # Differentiate old bare regex filters from slash-compatible filters.
    # Keep all original moderation/chat/thread restrictions in both branches.
    def filter_message(message):
        raw=getattr(message,'text',None)
        if not isinstance(raw,str) or NAME_RE.match(raw) is None:
            return False,False
        try:
            direct=old_filter.filter(message)
            if direct:
                return direct,False
            class BareView:
                def __init__(self,source):
                    self._source=source
                    self.text=raw[1:]
                def __getattr__(self,name):return getattr(self._source,name)
            legacy=old_filter.filter(BareView(message))
            if legacy:
                return legacy,True
        except (AttributeError, TypeError, ValueError):
            return False,False
        return False,False
    @functools.wraps(original)
    async def safe(update, context, *args, **kwargs):
        if not explicit_prefix(update):return None
        message=getattr(update,'effective_message',None)
        _,legacy=filter_message(message)
        chosen=_strip_for_legacy(update) if legacy else update
        result=original(chosen,context,*args,**kwargs)
        if inspect.isawaitable(result):return await result
        return result
    setattr(safe,MARK,True)
    try:
        from telegram.ext import filters as telegram_filters
        class PrefixOnly(telegram_filters.MessageFilter):
            def filter(self,message):
                result,_=filter_message(message)
                return result
        handler.filters=PrefixOnly()
        handler.callback=safe
        return True
    except (AttributeError,TypeError,ImportError):
        return False


def _wrap_router(owner):
    """Protect known preexisting bare-compatible command_name dispatchers."""
    func=getattr(owner,'command_name',None)
    if not callable(func) or getattr(func,MARK,False):
        return False
    @functools.wraps(func)
    def guarded(update,*args,**kwargs):
        if not explicit_prefix(update):
            return ''
        return func(update,*args,**kwargs)
    setattr(guarded,MARK,True)
    try:
        owner.command_name=guarded
        return True
    except (AttributeError,TypeError):
        return False



def _command_regex_handler(handler):
    """Identify only handlers with explicit regex command selectors.

    Generic TEXT handlers are left alone: statistics, moderation, cognitive and
    passive watchers must continue receiving ordinary messages.
    """
    filters_obj = getattr(handler,'filters',None)
    pending=[filters_obj]
    checked=set()
    while pending:
        candidate=pending.pop()
        if candidate is None or id(candidate) in checked:
            continue
        checked.add(id(candidate))
        pattern=getattr(candidate,'pattern',None)
        if hasattr(pattern,'pattern'):
            pattern=pattern.pattern
        if isinstance(pattern,str):
            # Regex that names literal commands or slash/dot entrypoints.
            command_words=('who','chess','play','find','tap','profile','ney',
                           'tts','gen','quiz','download','screen')
            if ('^' in pattern or '\\A' in pattern) and any(
                re.search(r'(?<![a-z])'+name+r'(?![a-z])',pattern,re.I)
                for name in command_words
            ):
                return True
        for attr in ('filters','base_filter','_base_filter'):
            nested=getattr(candidate,attr,None)
            if isinstance(nested,(list,tuple,set)):
                pending.extend(nested)
            elif nested is not None and nested is not candidate:
                pending.append(nested)
    return False

def _handler_kind(handler):
    cb=getattr(handler,'callback',None)
    if isinstance(handler,CommandHandler):
        return 'slash'
    if isinstance(handler,PrefixHandler):
        return 'custom_prefix'
    if isinstance(handler,MessageHandler) and (
            is_command_callback(cb) or _command_regex_handler(handler)):
        return 'command_only_message'
    return 'non_command'


def _normalize_dot(update):
    """Adapt .command to /command in callback-visible text, with no mutation."""
    message=getattr(update,'effective_message',None)
    raw=getattr(message,'text',None)
    if not isinstance(raw,str) or not raw.startswith('.'):
        return update
    class _MessageView:
        __slots__=('_original', 'text')
        def __init__(self,original):
            self._original=original
            self.text='/'+raw[1:]
        def __getattr__(self,name):return getattr(self._original,name)
    view=_MessageView(message)
    class _UpdateView:
        __slots__=('_original',)
        def __init__(self,original):self._original=original
        @property
        def effective_message(self):return view
        @property
        def message(self):
            return view if getattr(self._original,'message',None) is message else getattr(self._original,'message',None)
        @property
        def edited_message(self):
            return view if getattr(self._original,'edited_message',None) is message else getattr(self._original,'edited_message',None)
        def __getattr__(self,name):return getattr(self._original,name)
    return _UpdateView(update)


def _dot_handler(handler):
    original=getattr(handler,'callback',None)
    names=getattr(handler,'commands',())
    if not original or not names:
        return None
    async def dot_callback(update, context):
        # PrefixHandler already checked the .name command and supplied args.
        clean=_normalize_dot(update)
        response=original(clean,context)
        if inspect.isawaitable(response):
            return await response
        return response
    return PrefixHandler('.',list(names),dot_callback,filters=getattr(handler,'filters',None),
                         block=getattr(handler,'block',True))


# Commands whose duplicate legacy handlers (the only carriers of their ".name"
# clone) were removed. The live handler gets the dot clone instead.
RESTORE_DOTS=frozenset({'callhealth','delc','errors','help','nowplaying','queue','skip','p','rules','v'})


def restore_dots(app, names=RESTORE_DOTS):
    """Add the missing .name clone next to the live slash handler (run after all installs)."""
    have={n for hs in app.handlers.values() for h in hs if isinstance(h,PrefixHandler)
          for n in getattr(h,'commands',()) if str(n).startswith('.')}
    added=[]
    for group,handlers in list(app.handlers.items()):
        for h in list(handlers):
            if _handler_kind(h)!='slash':
                continue
            want=sorted(n for n in getattr(h,'commands',()) if n in names and '.'+n not in have)
            if not want:
                continue
            original=h.callback
            async def dot_callback(update, context, original=original):
                response=original(_normalize_dot(update),context)
                return await response if inspect.isawaitable(response) else response
            clone=PrefixHandler('.',want,dot_callback,filters=getattr(h,'filters',None),block=getattr(h,'block',True))
            app.add_handler(clone,group=group)
            handlers.remove(clone)
            handlers.insert(handlers.index(h)+1,clone)
            have.update('.'+n for n in want)
            added.extend(want)
    return added


def install(app, service=None):
    if app in _INSTALLED:
        return {'state':'already_installed'}
    affected=0;routers=0;dot_clones=0;skipped=[]
    ids=set()
    # Snapshot existing handlers. Passive observers are never wrapped.
    groups=list(getattr(app,'handlers',{}).items())
    existing_dot=set()
    for group,handlers in groups:
        for h in handlers:
            if isinstance(h,PrefixHandler):
                existing_dot.update((group,x) for x in getattr(h,'commands',()) if x.startswith('.'))
    for group,handlers in groups:
        for h in list(handlers):
            cb=getattr(h,'callback',None)
            owner=getattr(cb,'__self__',None)
            if owner is not None:
                for target in (owner,getattr(owner,'r',None)):
                    if target is None or id(target) in ids:
                        continue
                    ids.add(id(target))
                    routers+=int(_wrap_router(target))
            kind=_handler_kind(h)
            if kind in ('custom_prefix','command_only_message'):
                affected+=int(_wrap_cb(h))
            elif kind=='slash':
                names=sorted(getattr(h,'commands',()))
                if names and not all((group,'.'+n) in existing_dot for n in names):
                    try:
                        add=_dot_handler(h)
                        if add is not None:
                            app.add_handler(add,group=group)
                            # Place adjacent to its source command rather than
                            # after generic message observers in the same group.
                            group_list=app.handlers[group]
                            group_list.remove(add)
                            group_list.insert(group_list.index(h)+1,add)
                            dot_clones+=1
                            existing_dot.update((group,'.'+n) for n in names)
                    except Exception as exc:
                        skipped.append((type(h).__name__,type(exc).__name__))
    _INSTALLED.add(app)
    LOG.info('command prefix installed wrapped=%d routes=%d dot_handlers=%d skipped=%s',
             affected,routers,dot_clones,len(skipped))
    return {'wrapped':affected,'routers':routers,'dot_handlers':dot_clones,'skipped':skipped}
