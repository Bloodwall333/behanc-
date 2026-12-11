"""Top-ten leaderboard image, consistent with blue level cards."""
import io
from PIL import Image,ImageDraw
from .profile_renderer import font,fit,avatar_image
from .xp_engine import calculate_progress


def generate_ranking_card(rows, avatars=None, group_name='group'):
    avatars=avatars or {}
    w,h=1400,1650
    canvas=Image.new('RGB',(w,h),(8,25,64)); d=ImageDraw.Draw(canvas)
    for x in range(0,w,52):d.line((x,0,x,h),fill=(28,51,94))
    for y in range(0,h,52):d.line((0,y,w,y),fill=(28,51,94))
    d.text((75,55),'ranking  •  top 10',font=font(62,True),fill='white')
    name,face=fit(d,group_name,1150,30,17)
    d.text((77,144),name,font=face,fill=(158,199,244))
    for idx,row in enumerate(rows[:10]):
        y=217+idx*137
        outline=(73,178,238) if idx<3 else (46,82,137)
        bg=(23,65,137) if idx==0 else (18,49,108)
        d.rounded_rectangle((67,y,1330,y+117),radius=23,fill=bg,outline=outline,width=2)
        d.text((88,y+32),f'{idx+1:02}',font=font(33,True),fill=(181,228,255))
        avat=avatar_image(avatars.get(row['user_id']),(86,86))
        mask=Image.new('L',(86,86),0)
        ImageDraw.Draw(mask).rounded_rectangle((0,0,86,86),radius=21,fill=255)
        canvas.paste(avat,(166,y+16),mask)
        label=row['name']+('  @'+row['username'] if row.get('username') else '')
        label,face=fit(d,label,620,26,17)
        d.text((282,y+16),label,font=face,fill='white')
        stats=calculate_progress(int(row['messages']))
        d.text((282,y+58),f"{stats['messages']} messages  ·  level {stats['level']}  ·  {stats['xp']} xp",
               font=font(19),fill=(177,211,247))
        d.rounded_rectangle((950,y+49,1269,y+69),radius=10,fill=(10,25,68))
        filled=int(stats['fill_ratio']*319)
        if filled:d.rounded_rectangle((950,y+49,950+filled,y+69),radius=min(10,filled//2),fill=(91,194,248))
        d.text((957,y+76),f"{stats['percent']:.1f}% to next level",font=font(18),fill=(169,206,246))
    out=io.BytesIO();canvas.save(out,'JPEG',quality=88,optimize=True)
    return out.getvalue()
