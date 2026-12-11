"""Small dependency-free utilities shared by final modules."""
from __future__ import annotations
import re

def registered_commands(app):
    names=set()
    for handlers in getattr(app,'handlers',{}).values():
        for handler in handlers:
            if handler.__class__.__name__=='CommandHandler':
                names.update(c.lower() for c in getattr(handler,'commands',()) if isinstance(c,str))
    return frozenset(names)

def is_valid_prompt(value):
    if not isinstance(value,str):return False
    value=value.strip()
    if not 12<=len(value)<=260:return False
    if any(ord(c)<32 and c not in ('\n','\t') for c in value):return False
    if re.search(r'(https?://|www\.|@\w+|<\w|\b(?:password|token|api.?key|otp|login code)\b)',value,re.I):return False
    if re.search(r'\b(?:nude|sexual|porn|drugs|weapon|suicide|bully|harass|dox|stalk)\b',value,re.I):return False
    return True
