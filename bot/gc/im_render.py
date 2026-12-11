"""One-card /im render. Original black/violet Messages visual language; live stats only."""
from __future__ import annotations
from io import BytesIO
from PIL import Image,ImageDraw,ImageFilter
from .render import (WIDTH,HEIGHT,_outer_plate,_secondary,rounded_gradient,glow,
                     avatar,fit_font,font,_format_number)


def render_im(name,username,stats,progress,portrait=None,neighbors=(None,None),neighbor_photos=(None,None)):
    img=_outer_plate()
    # Erase ALL baked-in sample leaderboard data, then insert real rows.
    slate=Image.new('RGBA',(WIDTH,HEIGHT))
    rounded_gradient(slate,(245,-47,1284,224),116,(14,12,24,255),(19,12,32,255))
    rounded_gradient(slate,(260,623,1305,893),112,(16,11,29,255),(23,13,36,255))
    img.alpha_composite(slate)
    for i in range(2):
        # Top background means the adjacent higher-ranked member; bottom
        # background means the adjacent lower-ranked member, not stock top 2.
        entry=neighbors[i] if i<len(neighbors) else None
        if entry is None:
            continue  # Rank 1 has nobody above; last rank has nobody below.
        label=entry.get('username') or entry.get('name') or 'member'
        if entry.get('username'): label='@'+label.lstrip('@')
        photo=neighbor_photos[i] if i<len(neighbor_photos) else None
        img.alpha_composite(_secondary(label,entry['messages'],entry['rank'],photo,upper=(i==0)))
    # ONE primary card for ALL statistics. Background ranking cards are blurred.
    glow(img,(165,237,1380,669),105,(123,39,233,126),38)
    rounded_gradient(img,(145,235,1390,665),108,(23,20,37,255),(14,12,25,255),edge=(137,75,229,170))
    # Subtle purple top reflections.
    rim=Image.new('RGBA',(WIDTH,HEIGHT))
    rd=ImageDraw.Draw(rim)
    for k in range(48):
        opacity=max(0,int(58*(1-k/48)**2))
        rd.line((260,247+k,1292,247+k),fill=(154,76,242,opacity))
    mask=Image.new('L',(WIDTH,HEIGHT))
    ImageDraw.Draw(mask).rounded_rectangle((147,236,1388,663),108,fill=255)
    rim.putalpha(Image.composite(rim.getchannel('A'),Image.new('L',(WIDTH,HEIGHT)),mask))
    img.alpha_composite(rim.filter(ImageFilter.GaussianBlur(10)))
    # Avatar is always dynamic (Telegram photo or clean initials fallback).
    img.alpha_composite(avatar(portrait,245,name),(193,286))
    draw=ImageDraw.Draw(img)
    # Progress XP is only shown if the XP database provides a real value.
    pct='—' if progress is None else f'{max(0,min(100,float(progress))):.1f}%'
    rounded_gradient(img,(243,243,382,306),28,(238,231,255,255),(207,185,248,255))
    draw=ImageDraw.Draw(img)
    draw.text((313,274),pct,anchor='mm',font=font(32,True),fill=(23,17,40))
    # Main identity. Keep statistics legible even when names are long.
    name_text,name_font=fit_font(draw,str(name or 'member'),550,69,29,True)
    draw.text((480,313),name_text,font=name_font,fill=(247,242,255))
    if username:
        handle='@'+str(username).lstrip('@')
        handle,handle_font=fit_font(draw,handle,495,37,20,False)
        draw.text((482,405),handle,font=handle_font,fill=(174,145,219))
    # Total messages, isolated from the name by a divider.
    draw.line((1088,320,1088,453),fill=(130,74,194,128),width=2)
    count=_format_number(stats.get('total',0))
    ctext,cfont=fit_font(draw,count,258,81,41,True)
    draw.text((1327,319),ctext,font=cfont,anchor='ra',fill=(190,111,255),stroke_width=1,stroke_fill=(63,22,102))
    draw.text((1317,410),'messages',font=font(30),anchor='ra',fill=(170,148,209))
    # One internal horizontal divider and three inline metrics, NOT extra cards.
    draw.line((493,479,1325,479),fill=(100,65,151,170),width=2)
    cols=((505,'ranking',('#'+str(stats['rank'])) if stats.get('rank') else '—'),
          (790,"today's messages",_format_number(stats.get('today',0))),
          (1105,"today's rank",('#'+str(stats['today_rank'])) if stats.get('today_rank') else '—'))
    for x,label,value in cols:
        if x!=505:draw.line((x-18,511,x-18,622),fill=(109,64,167,140),width=2)
        # Icons are vector primitives; no emoji glyph font dependency.
        draw.rounded_rectangle((x,520,x+51,573),radius=17,outline=(164,113,255,210),width=3)
        if x==505:
            draw.ellipse((x+12,530,x+38,557),outline=(190,135,254),width=3)
            draw.line((x+25,557,x+25,563),fill=(190,135,254),width=3)
        elif x==790:
            draw.rounded_rectangle((x+11,535,x+41,553),radius=6,outline=(190,135,254),width=3)
        else:
            for j,h in enumerate((9,17,27)):
                draw.rounded_rectangle((x+11+j*12,561-h,x+18+j*12,561),radius=2,fill=(190,135,254))
        draw.text((x+65,519),label,font=font(22),fill=(177,160,213))
        v,ff=fit_font(draw,value,205 if x!=1105 else 153,52,32,True)
        draw.text((x+65,552),v,font=ff,fill=(200,134,254))
    # Floating Messages header, with violet glow and pill exactly as reference.
    glow(img,(626,166,953,276),55,(166,67,245,105),25)
    rounded_gradient(img,(606,178,950,273),48,(180,94,254,255),(148,61,236,255))
    ImageDraw.Draw(img).text((778,225),'Messages',anchor='mm',font=font(53),fill=(255,255,255))
    out=BytesIO()
    img.convert('RGB').save(out,format='JPEG',quality=92,optimize=True,subsampling=0)
    return out.getvalue()
