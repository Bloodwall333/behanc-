"""BEHANC v6.28.06 — plain, readable responses from untrusted AI text.

Pure stdlib, no Telegram access, no dependencies, no storage.
Tables are converted into prose, not forwarded as literal Markdown.
"""
from __future__ import annotations

import html
import re

_TABLE_DIVIDER = re.compile(r'^:?-{3,}:?$')
_MD_LINK = re.compile(r'\[([^\]]+)\]\((https?://[^)\s]+)\)')
_HEADER = re.compile(r'^\s*(?:BEHANC\s*[/|–—-]?\s*COGNITIVE|CHACAL\s*COGNITIVE)\s*[:\-–—]*\s*$', re.I)
_RULE = re.compile(r'^\s*(?:[-*_]\s*){3,}$')


def _cells(line: str):
    if '|' not in line or '\\|' in line: return None
    t = line.strip()
    if t.startswith('|'): t=t[1:]
    if t.endswith('|'): t=t[:-1]
    cols=[v.strip() for v in t.split('|')]
    return cols if len(cols)>1 and all(cols) else None


def _is_divider(line: str) -> bool:
    cols=_cells(line)
    return bool(cols and all(_TABLE_DIVIDER.fullmatch(c.replace(' ','')) for c in cols))


def _inline(text: str) -> str:
    """Remove presentation Markdown while preserving normal punctuation/code content."""
    s = _MD_LINK.sub(lambda m: m.group(1) + ' (' + m.group(2) + ')', text)
    s = re.sub(r'(?<!\w)(\*\*|__)(\S(?:.*?\S)?)\1(?!\w)', r'\2', s)
    s = re.sub(r'(?<!\w)([*_])(\S[^\n]*?\S|\S)\1(?!\w)', r'\2', s)
    s = re.sub(r'(?<!`)`([^`\n]+)`(?!`)', r'\1', s)
    s = re.sub(r'(?<!~)~~([^\n]+?)~~(?!~)', r'\1', s)
    return s.strip()


def _table_to_paragraphs(headers: list[str], rows: list[list[str]]) -> list[str]:
    output=[]
    for row in rows:
        if len(row)!=len(headers):
            # Even a malformed row is readable, never emit literal pipe grid.
            output.append(' — '.join(_inline(c) for c in row))
            continue
        if len(headers)==2:
            output.append(_inline(row[0]) + ': ' + _inline(row[1]))
        else:
            title=_inline(row[0])
            comparison='\n'.join(_inline(key)+': '+_inline(value) for key,value in zip(headers[1:],row[1:]))
            output.append(title+'\n'+comparison)
    return output


def normalize_ai_response(source: str, limit: int=3750) -> str:
    """Convert basic model markdown into Telegram-friendly plain text.

    Preserve code fences as indented *plain* code (without markdown delimiters).
    No title/header inserted, no parse-mode sentinels, no untrusted HTML.
    Keep a short Telegram-safe size limit; never introduce artificial summaries.
    """
    src = str(source or '').replace('\r\n','\n').replace('\r','\n')
    src = ''.join(c for c in src if c in '\n\t' or (ord(c)>=32 and ord(c)!=127))
    lines = src.split('\n')
    pieces=[]
    i=0; in_code=False
    while i<len(lines):
        raw=lines[i]
        stripped=raw.strip()
        if re.match(r'^```',stripped):
            in_code=not in_code
            i+=1;continue
        if in_code:
            # Preserve indentation for actual code; avoid parsing '*' in Python.
            pieces.append(raw.rstrip())
            i+=1;continue
        if not stripped or _HEADER.fullmatch(stripped) or _RULE.fullmatch(stripped):
            pieces.append('' if not stripped else '')
            i+=1;continue
        headers=_cells(stripped)
        if headers and i+1<len(lines) and _is_divider(lines[i+1]):
            rows=[];j=i+2
            while j<len(lines):
                cells=_cells(lines[j].strip())
                if not cells:break
                rows.append(cells);j+=1
            if rows:
                pieces.extend(_table_to_paragraphs([_inline(h) for h in headers],rows))
                pieces.append('')
                i=j;continue
        # When a model produced malformed pipe rows without an underlining rule
        # prefer readable inline separation over forwarding |---| Markdown.
        if headers:
            pieces.append(' — '.join(_inline(c) for c in headers))
            i+=1;continue
        line=re.sub(r'^\s{0,3}#{1,6}\s+', '', stripped)
        line=re.sub(r'^\s*>\s?', '', line)
        # User requested clean prose without visible Markdown bullet symbols.
        line=re.sub(r'^\s*[-*+]\s+', '', line)
        # preserve numbered items but never create Markdown formatting artifacts
        pieces.append(_inline(line))
        i+=1
    result='\n'.join(pieces)
    result=re.sub(r'\n{3,}', '\n\n', result).strip()
    # Telegram limits message text by UTF-16 code units, not just Python chars.
    # Keep a margin below 4096, including astral-plane characters.
    maxlen=max(100,min(limit,3750))
    total=0
    cut=len(result)
    for pos,char in enumerate(result):
        total+=2 if ord(char)>0xFFFF else 1
        if total>maxlen-1:
            cut=pos
            break
    if cut<len(result):
        boundary=result.rfind('\n\n',0,cut)
        if boundary<cut//2:boundary=result.rfind(' ',0,cut)
        if boundary<cut//2:boundary=cut
        result=result[:boundary].rstrip()+'…'
    return result or 'Não foi possível obter uma resposta em texto.'


def telegram_html(source: str) -> str:
    """Return escaped plain text, without header, for parse_mode='HTML'."""
    return html.escape(normalize_ai_response(source),quote=False)
