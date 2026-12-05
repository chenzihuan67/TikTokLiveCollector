"""Render production Pillow cards (Linux reference, not Win32 desktop proof).
Run: _runtime\\python\\python.exe preview_member_v320.py
"""
from pathlib import Path
import time,json
from PIL import Image,ImageDraw
import member_native_overlay as ov
import member_native_runtime as rt
import member_projection as mp

def main():
    out=Path(__file__).parent/'docs'/'validation_v3.20.0';out.mkdir(parents=True,exist_ok=True)
    cfg=dict(mp.DEFAULT,language='ja',active_background_opacity=94,show_previous_stats=False,show_first_event=False,show_frequency=False,show_unknown_history=False)
    cards=[]
    for i,(name,level,scenario) in enumerate([('🍓🐾優翔っち🦋🩷🎤',40,'long_absence'),('りゅ〜りゅ ฅฅ™',35,'frequent'),('山田・Alex 👩🏽‍💻 é 🇯🇵',30,'returning')]):
        entry,h=rt._make_preview(cfg,scenario,name,level,12)
        tags,lines=rt._line_set(rt._category(h,cfg)[0],level,12,h,cfg,entry,'join',1)
        cards.append(dict(id=str(i),name=name,tags=tags,lines=lines))
    for theme in ('studio','minimal','neon'):
        state=dict(cards=cards,settings=dict(cfg,member_theme=theme))
        im=ov.render_image(780,480,state);im.save(out/f'{theme}_780x480.png')
    # Synthetic busy table background; no personal screenshot data.
    bg=Image.new('RGBA',(780,480),(238,241,246,255));d=ImageDraw.Draw(bg)
    for y in range(0,480,24):
        d.rectangle((0,y,780,y+12),fill=(80+(y%120),100,130,255))
        for x in range(0,780,95):d.text((x,y),'OBS 01 / 234',fill=(255,255,255,255))
    for alpha in (0,94):
        im=ov.render_image(780,480,dict(cards=cards,settings=dict(cfg,active_background_opacity=alpha)))
        Image.alpha_composite(bg,im).save(out/f'busy_background_{alpha}.png')
    for width,height,scale in ((420,270,100),(780,480,150),(1280,720,200)):
        ov.render_image(width,height,dict(cards=cards,settings=dict(cfg,display_scale=scale),positioning=True)).save(out/f'scale_{scale}_{width}x{height}.png')
    # Replay the exact easing function used by the Win32 loop.
    frames=[];timings=[]
    for n in range(45):
        now=n/25
        current=cards[:1] if now<.6 else cards[1:2]+cards[:1]
        coords,_,_=ov._layout(780,480,current,cfg)
        anim={}
        for card,m,y in coords:
            if card['id']=='0':
                anim['0']=ov.motion_sample(12,y,.6,.56,False,now) if now>=.6 else ov.motion_sample(-20,12,0,.56,True,now)
            else:anim[card['id']]=ov.motion_sample(y-32,y,.6,.56,True,now)
        started=time.perf_counter();im=ov.render_image(780,480,dict(cards=current,settings=cfg),anim);timings.append((time.perf_counter()-started)*1000)
        frames.append(Image.alpha_composite(bg,im).convert('RGB'))
    frames[0].save(out/'motion.webp',save_all=True,append_images=frames[1:],duration=40,loop=0,lossless=True)
    (out/'render_metrics.json').write_text(json.dumps(dict(platform='Linux Pillow, not Windows',frames=len(frames),mean_ms=sum(timings)/len(timings),max_ms=max(timings),cache=str(ov._card_surface.cache_info())),indent=2))
    # A local contact sheet, all images at real pixels.
    sheet=Image.new('RGB',(780*3,520),(39,44,54));d=ImageDraw.Draw(sheet)
    for i,theme in enumerate(('studio','minimal','neon')):
        d.text((i*780+20,12),theme.upper()+' | 780 x 480 | Linux Pillow',fill='white')
        im=Image.open(out/f'{theme}_780x480.png');sheet.paste(im,(i*780,40),im)
    sheet.save(out/'themes.png')
if __name__=='__main__':main()
