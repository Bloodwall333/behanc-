"""Conservative global presentation layer for python-telegram-bot >=22.7.

No handler changes, no database writes, no Telegram API calls and no MTProto access.
The native client can render colors only where the client supports Bot API styles.
Opt-out: MG79_COLOR_BUTTONS=0 and/or MG79_SENTENCE_CASE=0 before boot.
"""
from __future__ import annotations
import functools
import inspect
import logging
import os
import re

LOG=logging.getLogger('media_guard.ui79')
_APPLIED=False

# The Telegram native API accepts only primary/blue, success/green, danger/red.
_BLUE=re.compile(r'\b(refresh|retry|reload|back|previous|next|page|help|menu|info|settings|select|search|details|more|history|flip|undo|change|queue|status)\b',re.I)
_RED=re.compile(r'\b(cancel|delete|remove|decline|reject|resign|stop|close|leave|exit|quit|ban|disable|refund|discard|no thanks|not now)\b',re.I)
_GREEN=re.compile(r'\b(accept|confirm|approve|start|open|join|play|save|enable|resume|send|purchase|buy|vote|yes|continue)\b',re.I)

def color_for(label):
    text=str(label or '')
    if _BLUE.search(text):return 'primary'  # link refresh always blue
    if _RED.search(text):return 'danger'
    if _GREEN.search(text):return 'success'
    return 'primary'

def sentence_case(value):
    """Only first literal letter; never lower-case names, links or tokens."""
    if not isinstance(value,str) or not value:return value
    m=re.match(r'^(\s*)([a-zà-öø-ÿ])',value)
    if not m:return value
    if value.lstrip().startswith(('http','www.')):return value
    a,b=m.span(2)
    return value[:a]+value[a:b].upper()+value[b:]

def button_label(value):
    if not isinstance(value,str) or not value:return value
    if value.lstrip().startswith(('/', '@', 'http')):return value
    return sentence_case(value)

def _color_buttons(button_type):
    original=button_type.__init__
    if getattr(original,'_mg79',False):return False
    sig=inspect.signature(original)
    if 'style' not in sig.parameters or 'text' not in sig.parameters:
        LOG.warning('MG79 native button theme unsupported for %s',button_type.__name__)
        return False
    @functools.wraps(original)
    def themed(self,*args,**kwargs):
        bound=sig.bind_partial(self,*args,**kwargs)
        current=bound.arguments.get('text')
        if isinstance(current,str):
            bound.arguments['text']=button_label(current)
            if not bound.arguments.get('style'):
                bound.arguments['style']=color_for(current)
        return original(*bound.args,**bound.kwargs)
    themed._mg79=True
    button_type.__init__=themed
    return True

def _cap_messages(bot_class,method,field):
    original=bot_class.__dict__.get(method)
    if original is None or getattr(original,'_mg79',False):return False
    sig=inspect.signature(original)
    if field not in sig.parameters:return False
    @functools.wraps(original)
    async def themed(self,*args,**kwargs):
        bound=sig.bind_partial(self,*args,**kwargs)
        # Preserve formatted HTML, Markdown, custom entities and structured payloads.
        if not bound.arguments.get('parse_mode') and not bound.arguments.get('entities') and not bound.arguments.get('caption_entities'):
            val=bound.arguments.get(field)
            if isinstance(val,str) and not val.lstrip().startswith(('```','<','*','_','#','[','>','/','@','{','http','www.')):
                revised=sentence_case(val)
                if revised!=val:bound.arguments[field]=revised
        return await original(*bound.args,**bound.kwargs)
    themed._mg79=True
    setattr(bot_class,method,themed)
    return True

def install_ui_theme():
    global _APPLIED
    if _APPLIED:return
    try:
        from telegram import Bot, InlineKeyboardButton, KeyboardButton
        from telegram.ext import ExtBot
        if os.environ.get('MG79_COLOR_BUTTONS','1')!='0':
            for cls in (InlineKeyboardButton,KeyboardButton):_color_buttons(cls)
        if os.environ.get('MG79_SENTENCE_CASE','1')!='0':
            for cls in (Bot,ExtBot):
                for method,field in (
                    ('send_message','text'),('edit_message_text','text'),
                    ('send_photo','caption'),('send_video','caption'),
                    ('send_document','caption'),('send_animation','caption'),
                    ('send_audio','caption'),('edit_message_caption','caption')):
                    _cap_messages(cls,method,field)
        _APPLIED=True
        LOG.info('MG79 | interface enabled | button styles=%s | sentence case=%s',
                 os.environ.get('MG79_COLOR_BUTTONS','1'),os.environ.get('MG79_SENTENCE_CASE','1'))
    except Exception as exc:
        # Display improvements must not interrupt the Telegram bot startup.
        LOG.warning('MG79 | visual enhancement unavailable: %s',type(exc).__name__)
