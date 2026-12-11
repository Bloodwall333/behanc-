"""Call and quiz ranking presentation only. Source statistics stay in call_quiz_cards_v62754."""
from __future__ import annotations
from PIL import ImageDraw
from .core import background,bloom,glass,framed_avatar,centered_text,font,icon,save,clean,WHITE,MUTED

WIDTH,HEIGHT=1672,941

def render_card(mode,payload,avatar):
    if mode not in ('call','quiz'):raise ValueError('Unsupported panel')
    p=dict(payload)
    im=background((WIDTH,HEIGHT)).copy()
    # One coherent dark optical plate with reserved horizontal content regions.
    card=(168,66,1504,862)
    glass(im,card,64,fill=(14,16,22,190),edge=(245,246,252,164),blur=36,glow=True)
    # Gentle white highlights at opposite corners.
    bloom(im,[((178,76,316,220),70,48),((1320,70,1510,220),66,60)],blur=32)
    d=ImageDraw.Draw(im,'RGBA')
    badge=(227,123,366,256)
    glass(im,badge,26,fill=(20,22,29,208),edge=(250,251,255,157),blur=17,glow=False)
    icon(im,'audio' if mode=='call' else 'brain',(264,151,64,72))
    d=ImageDraw.Draw(im)
    d.text((396,128),'/cw' if mode=='call' else '/qw',font=font(56,True),fill=WHITE)
    title='Call ranking' if mode=='call' else 'Quiz ranking'
    d.text((396,194),title,font=font(58,True),fill=WHITE)
    d.text((398,263),'Persistent voice-call analytics' if mode=='call' else 'Persistent cognitive quiz analytics',font=font(21),fill=MUTED)
    framed_avatar(im,avatar,(1243,125,1447,329),clean(p.get('display_name')),rounded='circle')

    # Align first-row boxes to fixed columns.
    for label,value,kind,x0 in (('Rank',('#'+str(p['rank'])) if p.get('rank') is not None else '—','crown',226),
                                 ('Compared',str(p.get('population')) if p.get('population') else '—','users',698)):
        glass(im,(x0,338,x0+441,452),25,fill=(21,24,31,167),edge=(244,247,255,110),blur=16,glow=False)
        glass(im,(x0+18,350,x0+94,437),17,fill=(21,23,28,220),edge=(249,250,255,115),blur=12,glow=False)
        icon(im,kind,(x0+25,362,62,62))
        d=ImageDraw.Draw(im)
        d.text((x0+111,355),label,font=font(22),fill=MUTED)
        d.text((x0+111,390),value,font=font(38,True),fill=WHITE)

    if mode=='call':
        rows=[
            ('Total hours in call',str(p.get('hours_text') or 'No verified data'),'clock'),
            ('Most active days',str(p.get('days_text') or 'No observed participation'),'audio'),
            ('Last observation',str(p.get('last_seen_text') or 'No observation'),'calendar'),
        ]
        start,height,gap=468,112,13
    else:
        rows=[
            ('Correct answers',str(p.get('correct',0)),'check'),
            ('Wrong answers',str(p.get('incorrect',0)),'wrong'),
            ('Accuracy',str(p.get('accuracy_text') or 'No sample'),'target'),
            ('Answered total',str(p.get('answered',0)),'file'),
        ]
        start,height,gap=467,86,10

    for i,(label,value,kind) in enumerate(rows):
        y=start+i*(height+gap)
        glass(im,(226,y,1448,y+height),24,fill=(25,27,33,142),edge=(255,255,255,96),blur=17,glow=False)
        glass(im,(248,y+11,320,y+height-11),17,fill=(19,22,28,218),edge=(240,244,255,93),blur=13,glow=False)
        icon(im,kind,(259,y+(height-54)//2,50,54))
        d=ImageDraw.Draw(im)
        if mode=='quiz':
            d.text((344,y+11),label,font=font(21),fill=MUTED)
            txt=value if len(value)<80 else value[:77]+'…'
            from .core import fitting
            s,f=fitting(d,txt,1068,32,17,True)
            d.text((344,y+43),s,font=f,fill=WHITE)
        else:
            d.text((344,y+15),label,font=font(22),fill=MUTED)
            from .core import fitting
            s,f=fitting(d,value,1068,34,18,True)
            d.text((344,y+59),s,font=f,fill=WHITE)
    return save(im)
