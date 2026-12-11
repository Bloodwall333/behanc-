"""Non-invasive compact screen presentation; retains all diagnostics on Telegraph.

A download blockquote is temporary. Playback status never reuses stale transfer
percentages or artificially reports remote FPS/latency.
"""
from __future__ import annotations
import html
import re
def time_label(seconds):
    if seconds is None or not isinstance(seconds, (int,float)) or seconds < 0:
        return 'unknown'
    seconds=int(seconds)
    if seconds>=3600:return f'{seconds//3600}h {(seconds%3600)//60}m'
    if seconds>=60:return f'{seconds//60}m {seconds%60}s'
    return f'{seconds}s' 


def pick(lines,key):
    for line in lines:
        if line.casefold().startswith(key.casefold()+':'):
            return line.split(':',1)[1].strip()[:95]
    return ''


def compose_screen_caption(screen,raw,page='',disabled=False):
    stage=str(getattr(screen,'_state','preparing') or 'preparing').lower()
    raw=str(raw or '')
    first=raw.splitlines()[0].strip().lower() if raw.splitlines() else ''
    if 'failed' in first and ('screen' in first):stage='failed'
    elif 'ended' in first and ('screen' in first):stage='ended'
    elif 'stopped' in first and ('screen' in first):stage='stopped'
    elif getattr(screen,'_paused',False):stage='paused'

    # A playlist downloads its NEXT item while the PREVIOUS item is still live.
    # Therefore never hide transfer metrics simply because screen._state == live.
    downloading=('downloading' in first or
                 ('progress:' in raw.lower() and 'size:' in raw.lower()))
    current_stage='downloading' if downloading else stage
    title=html.escape(str(getattr(screen,'_title','') or 'Preparing media')[:86])
    index=int(getattr(screen,'_playlist_index',0) or 0)
    total=int(getattr(screen,'_playlist_total',0) or 0)
    output=[f'<b>screen · {html.escape(current_stage)}</b>',title]
    if total or index:
        output.append(f'playlist {index}/{total or "?"}')
    duration=getattr(screen,'_duration',None)
    if stage in ('live','paused') and not downloading:
        elapsed=screen.position()
        output.append(f'playback {time_label(elapsed)} / {time_label(duration)}' if duration else
                      f'playback {time_label(elapsed)}')
    if downloading:
        # Retain the source-reported numbers. Unknown ETA/size stays unknown.
        items=[]
        for key,label in [('Item','item'),('Progress','progress'),('Size','size'),
                          ('Downloaded','received'),('Speed','speed'),('ETA','remaining')]:
            value=pick(raw.splitlines(),key)
            if value:
                items.append(f'{label}: {html.escape(value)}')
        if items:
            output.append('<blockquote>'+'\n'.join(items)+'</blockquote>')
    if stage=='failed':output.append('Stream interrupted. Check the technical report.')
    if page:
        output.append(f'<a href="{html.escape(page,quote=True)}">Technical report</a>')
    elif disabled:
        output.append('Technical report unavailable')
    else:
        output.append('Connecting to Telegraph…')
    return '\n'.join(output)[:1000]
