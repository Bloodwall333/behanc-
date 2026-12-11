"""/d: horizontal snowy reference, ranks placed 2 | 1 | 3."""
import logging,time
from .common import LOCK,clean
from .layers import base,label,photo,encode,GOLD,SILVER,BRONZE

SIZE=(1536,961)
POSITIONS={
 2:{'photo':(203,564,425,786),'name':(175,752,461,793),'count':(254,810,478,857),'colors':SILVER},
 1:{'photo':(640,539,896,795),'name':(619,750,928,794),'count':(685,808,953,858),'colors':GOLD},
 3:{'photo':(1119,568,1339,788),'name':(1090,752,1370,795),'count':(1161,809,1381,857),'colors':BRONZE}}
LOG=logging.getLogger('media_guard.rank44.d')

def render(rows,avatars,date_label,*,output='JPEG',return_layout=False):
    started=time.perf_counter();layout=[]
    with LOCK:
        canvas=base('d').copy()
        if canvas.size!=SIZE:raise ValueError('TOP 3 reference size')
        label(canvas,date_label,(642,320,896,358),32,face='Display.ttf',minimum=19)
        for rank in (2,1,3):
            spec=POSITIONS[rank]
            if rank>len(rows):
                label(canvas,'—',spec['name'],30,face='Display.ttf');label(canvas,'No recorded member',spec['count'],20,face='Display.ttf');continue
            row=rows[rank-1];uid=int(row['user_id']);name=clean(row.get('name')) or f'User {uid}'
            handle='@'+clean(row['username']).lstrip('@') if row.get('username') else name
            photo(canvas,avatars.get(uid),name,spec['photo'],bottom=742 if rank==1 else 744)
            shown=label(canvas,handle,spec['name'],30,minimum=16)
            messages=int(row['messages']);label(canvas,f'{messages:,} messages',spec['count'],35,face='Display.ttf',minimum=16,colors=spec['colors'])
            layout.append({'rank':rank,'user_id':uid,'messages':messages,'shown':shown})
        raw=encode(canvas,output);canvas.close()
    LOG.info('RANK44 D RENDER | elapsed_ms=%.1f bytes=%d',(time.perf_counter()-started)*1000,len(raw))
    return (raw,layout) if return_layout else raw
