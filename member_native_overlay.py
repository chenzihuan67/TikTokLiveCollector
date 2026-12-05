"""Small, real per-pixel-alpha member window for Windows, not a browser popup.

Reads the Collector's existing in-memory member view. No TikTok connection,
DB writes, event archive, web server, global installation or external files.
Uses Pillow from the same portable Python runtime and Windows UpdateLayeredWindow.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import sys
import threading
import time
import urllib.request
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont, ImageOps
import member_unicode as unicode_text

def font(size, lang='ja', bold=False):
    # One native font cannot cover CJK, emoji, combining marks and symbol alphabets.
    # Keep a regular face for layout; actual drawing uses fallback per grapheme.
    return unicode_text.primary_font(size,lang,bold)


def text_width(draw, s, f, lang='ja', bold=False):
    return unicode_text.text_width(draw,s,getattr(f,'size',12),lang,bold)


def wrap_text(draw, text, f, width, maxlines=2, lang='ja', bold=False, continuation_width=None):
    return unicode_text.wrap_text(draw,text,getattr(f,'size',12),width,maxlines,lang,bold,continuation_width)


def card_metrics(draw, card, width, scale, lang, body_lines=3,cfg=None):
    """Stable typographic layout: never reduce font size just to pack extra cards.

    Event history stays in the backend; this is a readable *summary* for a
    second monitor, not a raw event dump. More data may be shown in the operator UI.
    """
    cfg=cfg or {}
    name_size=max(8,round(cfg.get("name_font_size",28)*scale))
    meta_size=max(8,round(cfg.get("meta_font_size",16)*scale))
    body_size=max(8,round(cfg.get("body_font_size",19)*scale))
    bold=cfg.get("text_style")=="bold"
    titlefont=font(name_size,lang,True)
    smallfont=font(meta_size,lang,True)
    linefont=font(body_size,lang,bold)
    # Separate the important user level from the less important category text.
    level_label=''
    normal_tags=[]
    for raw in (card.get('tags') or []):
        t=str(raw)
        match=re.fullmatch(r'(?:視聴者レベル|ユーザーレベル|用户等级|用戶等級|Viewer level|Lv)\s*([0-9]{1,3})',t,re.I)
        if match and not level_label:
            level_label='Lv'+match.group(1)
        else:
            historical=re.fullmatch(r'(?:Previously recorded level|上次记录的等级|前回記録したレベル)\s*([0-9]{1,3})',t,re.I)
            if historical and not level_label:
                prefix={'ja':'前回','zh':'上次','en':'Prior'}.get(lang,'Prior')
                level_label=f'{prefix} Lv{historical.group(1)}'
            else:
                normal_tags.append(t)
    # Every real UID reserves a stable circular portrait slot, including while
    # the photo is loading. This prevents movement/reflow on image completion.
    avatar_size=max(32,round(42*scale)) if card.get('uid') else 0
    textw=max(90,width-40)
    badge_width=max(58,round(66*scale),round(text_width(draw,level_label,smallfont,lang,True))+20) if level_label else 0
    # When the badge would leave less than two ideographs, put it below the name.
    stacked=bool(level_label and textw-badge_width-18-avatar_size-12<2*name_size)
    if stacked and badge_width>textw:
        normal_tags.insert(0,level_label)
        level_label='';badge_width=0;stacked=False
    name_width=max(40,textw-(badge_width+18 if level_label and not stacked else 0)
                   -(avatar_size+round(12*scale) if avatar_size else 0))
    name=wrap_text(draw,card.get('name',''),titlefont,name_width,max(1,min(4,int(cfg.get('card_name_lines',2)))),lang,True, continuation_width=textw)
    tags=wrap_text(draw,('TEST  ·  ' if card.get('test') else '')+'  ·  '.join(normal_tags),smallfont,textw,1,lang,True)
    body_lines=max(1,min(7,int(cfg.get('card_body_lines',body_lines))))
    lines=[]
    for entry in (card.get('lines') or [])[:8]:
        if len(lines)>=body_lines:break
        remaining=body_lines-len(lines)
        # A timestamp that fits on its own line should never break inside the date.
        timestamp=re.fullmatch(r'(.*?)(?: · |[:：] ?)(\d{4}/\d{2}/\d{2} \d{2}:\d{2})',entry)
        if (timestamp and remaining>=2 and text_width(draw,entry,linefont,lang,bold)>textw
                and text_width(draw,timestamp[2],linefont,lang,bold)<=textw):
            lines.extend(wrap_text(draw,timestamp[1],linefont,textw,remaining-1,lang,bold))
            lines.append(timestamp[2])
        else:
            lines.extend(wrap_text(draw,entry,linefont,textw,remaining,lang,bold))
    lines=lines[:body_lines]
    nameheight=max(round(40*scale),name_size+9,meta_size+15 if level_label else 0,
                   avatar_size+round(8*scale) if avatar_size else 0)
    badge_height=max(26,round(28*scale),smallfont.size+10) if level_label else 0
    badge_row=badge_height+6 if stacked else 0
    tagheight=max(round(27*scale),meta_size+9)
    lineheight=max(round(32*scale),body_size+11)
    extra_height=max(0,min(240,int(cfg.get('card_extra_height',0))))
    height=round(28*scale)+badge_row+len(name)*nameheight+len(tags)*tagheight+len(lines)*lineheight+round(extra_height*scale)
    return {'badge_width':badge_width,'badge_height':badge_height,'badge_row':badge_row,'height':max(round(86*scale),height),'name':name,'tags':tags,'lines':lines,'level':level_label,
            'titlefont':titlefont,'smallfont':smallfont,'linefont':linefont,
            'nameheight':nameheight,'tagheight':tagheight,'lineheight':lineheight,'avatar_size':avatar_size}


_MEASURE_KEYS=('name_font_size','meta_font_size','body_font_size','text_style',
               'card_extra_height','card_name_lines','card_body_lines')


@lru_cache(maxsize=96)
def _measured_card(name,tags,lines,test,uid_present,width,scale,lang,style):
    draw=ImageDraw.Draw(Image.new('RGBA',(1,1)))
    return card_metrics(draw,dict(name=name,tags=tags,lines=lines,test=test,
                                  uid='avatar-slot' if uid_present else ''),
                        width,scale,lang,cfg=dict(style))


def _layout(width,height,cards,cfg):
    """Return coordinates for as many full-size cards as fit, without shrinking text."""
    style=tuple((key,cfg[key]) for key in _MEASURE_KEYS if key in cfg)
    lang=cfg.get('language') if cfg.get('language') in ('ja','zh','en') else 'ja'
    scale=max(.60,min(4.,float(cfg.get('display_scale',100))/100))
    gap=max(0,min(30,int(cfg.get('scroll_gap_px',9))))
    top=42 if cfg.get('_positioning') else 12
    bottom=12
    avail=max(60,height-top-bottom)
    result=[];used=0
    for c in cards:
        m=_measured_card(c.get('name',''),tuple(c.get('tags') or ()),tuple(c.get('lines') or ()),
                         bool(c.get('test')),bool(c.get('uid')),width-28,scale,lang,style)
        if used+(gap if result else 0)+m['height']>avail:break
        if result:used+=gap
        used+=m['height'];result.append((c,m))
    direction=cfg.get('scroll_direction','up')
    # Anchor the first card directly below the guide. The previous bottom
    # alignment left a huge blank rectangle above a lone VIP on real displays.
    # 'up'/'down' still select the entry/removal animation direction; they
    # must not cause the text to jump to the bottom of a tall empty viewport.
    y=top
    coords=[]
    for c,m in result:
        coords.append((c,m,y))
        y+=m['height']+gap
    return coords,scale,lang



@lru_cache(maxsize=128)
def _avatar_bitmap(uid, revision, diameter):
    uid=str(uid or '').strip()
    if not uid.isascii() or not uid.isdigit() or not revision or diameter<8:
        return None
    hashed=hashlib.sha256(uid.encode('ascii')).hexdigest()
    path=Path(__file__).resolve().parent/'config'/'avatars'/hashed[:2]/(hashed+'.png')
    try:
        with Image.open(path) as source:
            pic=ImageOps.fit(source.convert('RGBA'),(diameter,diameter),method=Image.Resampling.LANCZOS)
        mask=Image.new('L',(diameter,diameter),0)
        ImageDraw.Draw(mask).ellipse((0,0,diameter-1,diameter-1),fill=255)
        pic.putalpha(mask)
        return pic
    except (OSError,ValueError):
        return None


def _paint_avatar(image, card, x, y, diameter, opacity):
    # Placeholder and bitmap are identical in size. Drawing does not affect
    # alert lifetimes, stack layout, window geometry, or archive contents.
    pos=(round(x),round(y))
    d=ImageDraw.Draw(image,'RGBA')
    alpha=max(0,min(255,round(255*opacity)))
    uid=card.get('uid')
    pic=_avatar_bitmap(uid,card.get('avatar_revision'),diameter)
    if pic is not None:
        if alpha<255:
            pic=pic.copy();pic.putalpha(pic.getchannel('A').point(lambda a:round(a*alpha/255)))
        image.alpha_composite(pic,pos)
    else:
        d.ellipse((pos[0],pos[1],pos[0]+diameter-1,pos[1]+diameter-1),
                  fill=(41,62,81,alpha),outline=(142,184,206,alpha),width=max(1,diameter//20))
        cx=pos[0]+diameter//2;cy=pos[1]+diameter//2
        rr=max(3,diameter//7)
        d.ellipse((cx-rr,cy-diameter//4-rr,cx+rr,cy-diameter//4+rr),fill=(180,210,222,alpha))
        d.arc((cx-diameter//4,cy-diameter//12,cx+diameter//4,cy+diameter//2),185,355,
              fill=(180,210,222,alpha),width=max(2,diameter//13))

def _draw_card_pixels(image, card, y, width, scale, bg, content, lang, opacity=1.0, text_plate=.82, x_offset=0, theme='studio', metrics=None,cfg=None):
    """A large readable name, short clear summary and independent card alpha."""
    if opacity<=0:return
    cfg=cfg or {}
    d=ImageDraw.Draw(image,'RGBA')
    x=14+x_offset;w=width-28
    m=metrics or card_metrics(d,card,w,scale,lang,cfg=cfg)
    h=m['height'];y=round(y)
    bg_alpha=round(255*bg*opacity)
    text_alpha=round(255*content*opacity)
    def color(key,default):
        value=cfg.get(key,default)
        if not isinstance(value,str) or not re.fullmatch(r"#[0-9a-fA-F]{6}",value):value=default
        return tuple(int(value[i:i+2],16) for i in (1,3,5))+(text_alpha,)
    bold=cfg.get("text_style")=="bold"
    outline=2 if cfg.get("text_style")=="outline" else (1 if bg<.35 else 0)
    # Restrained, high-contrast streaming HUD: no thick neon box, no nested
    # label rectangles. The entire desktop outside the *actual card* stays 0 alpha.
    palette={
      'studio':((18,24,35),(104,217,190),(188,211,220)),
      'minimal':((28,29,32),(207,211,220),(211,214,223)),
      'neon':((29,24,43),(181,156,235),(219,209,239)),
    }
    base,accent,thin=palette.get(theme,palette['studio'])
    if bg_alpha:
        d.rounded_rectangle((x+2,y+5,x+w+2,y+h+5),radius=17,fill=(0,0,0,round(bg_alpha*.22)))
        d.rounded_rectangle((x,y,x+w,y+h),radius=17,fill=(*base,bg_alpha))
        d.rounded_rectangle((x,y,x+w,y+h),radius=17,
                            outline=(*thin,min(95,bg_alpha)),width=1)
        d.rounded_rectangle((x+1,y+15,x+5,y+h-15),radius=2,fill=(*accent,round(min(220,bg_alpha*1.1))))
    # Independently outlined text stays legible when the user sets background=0.
    stroke=(0,0,0,min(255,int(text_alpha*.97)))
    xx=x+15;yy=y+11
    # A narrow per-line backing makes text readable over OBS tables, subtitles,
    # and bright areas. Everything *outside* the actual text stays alpha=0.
    # This is separate from the big card background, so the user can choose
    # card background 0% without unreadable free-floating text.
    # No striped black rectangles within a readable solid card. If the user
    # requests a fully clear card, retain subtle text-only backing as fallback.
    plate_alpha=max(0,min(242,round(228*text_plate*opacity))) if bg<.35 else 0
    def plate(label,yy,size,step,bold=False):
        if not plate_alpha or not label:return
        max_right=x+w-10
        needed=unicode_text.text_width(d,label,size,lang,bold)
        right=min(max_right,round(xx+needed+9))
        if right<=xx+5:return
        d.rounded_rectangle((xx-7,yy-3,right,yy+step-3),radius=7,
                            fill=(*base,plate_alpha))
    if m['level']:
        pill_w=m['badge_width'];pill_h=m['badge_height']
        px=x+w-pill_w-12
        badge_y=y+12
        if m['badge_row']:
            px=xx;badge_y+=len(m['name'])*m['nameheight']
        d.rounded_rectangle((px,badge_y,px+pill_w,badge_y+pill_h),radius=8,
                            fill=(*accent,round(230*content*opacity)))
        unicode_text.draw_text(d,(px+(pill_w-text_width(d,m['level'],m['smallfont'],lang,True))/2,badge_y+(pill_h-m['smallfont'].size)/2),m['level'],m['smallfont'].size,lang,True,
                               (15,28,33,text_alpha),0,None)
    if m['avatar_size']:
        _paint_avatar(image,card,xx,yy,m['avatar_size'],content*opacity)
    for index,line in enumerate(m['name']):
        # The portrait sits beside the first nickname line, not behind text.
        if index==0 and m['avatar_size']:
            xx=x+15+m['avatar_size']+round(12*scale)
        else:
            xx=x+15
        plate(line,yy,m['titlefont'].size,m['nameheight'],True)
        unicode_text.draw_text(d,(xx,yy),line,m['titlefont'].size,lang,True,
                               color('name_color','#ffffff'),outline,stroke)
        yy+=m['nameheight']
    xx=x+15
    yy+=m['badge_row']
    if m['tags']:
        yy+=1
        for line in m['tags']:
            plate(line,yy,m['smallfont'].size,m['tagheight'],True)
            unicode_text.draw_text(d,(xx,yy),line,m['smallfont'].size,lang,True,
                                   color('meta_color','#bcd3dc'),outline,stroke)
            yy+=m['tagheight']
    for line in m['lines']:
        plate(line,yy,m['linefont'].size,m['lineheight'],bold)
        unicode_text.draw_text(d,(xx,yy),line,m['linefont'].size,lang,bold,
                               color('body_color','#ebf0f6'),outline,stroke)
        yy+=m['lineheight']


@lru_cache(maxsize=12)
def _card_surface(encoded,width,scale,bg,content,lang,text_plate,theme,body_lines,name_lines,tag_lines,style="{}"):
    card=json.loads(encoded)
    cfg=json.loads(style)
    m=card_metrics(ImageDraw.Draw(Image.new('RGBA',(1,1))),card,width-28,scale,lang,body_lines,cfg)
    surface=Image.new('RGBA',(width,m['height']+7))
    _draw_card_pixels(surface,card,0,width,scale,bg,content,lang,
                      text_plate=text_plate,theme=theme,metrics=m,cfg=cfg)
    return surface


def draw_card(image,card,y,width,scale,bg,content,lang,opacity=1.,text_plate=.82,x_offset=0,theme='studio',metrics=None,cfg=None):
    # Rasterize text only on content/style/size changes, never per motion frame.
    encoded=json.dumps(card,ensure_ascii=False,sort_keys=True)
    surface=_card_surface(encoded,width,scale,bg,content,lang,text_plate,theme,
                          len(metrics['lines']) if metrics is not None else 3,
                          len(metrics['name']) if metrics is not None else 2,
                          len(metrics['tags']) if metrics is not None else 1,
                          json.dumps({k:v for k,v in (cfg or {}).items() if k.endswith('_font_size') or k.endswith('_color') or k in ('text_style','card_extra_height','card_body_lines','card_name_lines')},sort_keys=True))
    if opacity<1:
        surface=surface.copy()
        surface.putalpha(surface.getchannel('A').point(lambda a:round(a*max(0.,opacity))))
    image.alpha_composite(surface,(round(x_offset),round(y)))


def draw_positioning_guide(image, language='ja'):
    """Thin positioning border + tiny header; never cover a member card."""
    w,h=image.size
    guide=Image.new('RGBA',(w,h),(0,0,0,0))
    d=ImageDraw.Draw(guide,'RGBA')
    # Layered Win32 hit testing ignores alpha=0 pixels. Make the inner
    # 16px perimeter a virtually invisible (>0 alpha) interaction strip,
    # but ONLY while the explicit positioning guide is enabled. Elsewhere
    # the desktop remains truly transparent and click-through.
    grip=16
    if w>grip*2 and h>grip*2:
        faint=(64,198,226,1)
        d.rectangle((0,0,w-1,grip-1),fill=faint)
        d.rectangle((0,h-grip,w-1,h-1),fill=faint)
        d.rectangle((0,grip,grip-1,h-grip-1),fill=faint)
        d.rectangle((w-grip,grip,w-1,h-grip-1),fill=faint)
    d.rectangle((0,0,w-1,h-1),outline=(64,198,226,175),width=2)
    # Small draggable tab kept above the reserved content area.
    labels={'zh':'拖动定位 · 四角可调整大小','ja':'ドラッグで移動 · 四隅でサイズ変更',
            'en':'Drag to move · Corners to resize'}
    label=labels.get(language,labels['ja'])
    right=min(w-11,max(200,round(8+text_width(d,label,font(12,language),language)+22)))
    d.rounded_rectangle((9,7,right,37),radius=6,fill=(8,25,41,205))
    unicode_text.draw_text(d,(17,13),label,12,language,False,(255,255,255,245),1,(0,0,0,245))
    for xx in (0,w-10):
        for yy in (0,h-10):
            d.rectangle((xx,yy,xx+9,yy+9),fill=(75,210,239,195))
    return Image.alpha_composite(image,guide)


def render_image(width,height,state,animation=None,background=None):
    """True transparent RGBA, no text overlap, no auto-compress-all-cards."""
    width=max(320,min(4096,int(width)))
    height=max(220,min(4096,int(height)))
    cfg=dict(state.get('settings') or {})
    cfg['_positioning']=bool(state.get('positioning'))
    cards=sorted(list(state.get('preview') or [])+list(state.get('cards') or []),key=lambda c:c.get('order',0))
    bg=max(0,min(1,float(cfg.get('active_background_opacity',0))/100))
    content=max(0,min(1,float(cfg.get('active_content_opacity',100))/100))
    plate=max(0,min(1,float(cfg.get('text_plate_opacity',82))/100))
    image=background if background is not None else Image.new('RGBA',(width,height),(0,0,0,0))
    if not cards:
        return draw_positioning_guide(image,cfg.get('language','ja')) if cfg['_positioning'] else image
    coords,scale,lang=_layout(width,height,cards,cfg)
    for c,m,y in reversed(coords):
        key=str(c.get('id',''))
        if animation and key in animation:
            values=animation[key];y,opacity=values[:2];offset=values[2] if len(values)>2 else 0
        else:opacity=1.0;offset=0
        draw_card(image,c,y,width,scale,bg,content,lang,opacity=opacity,text_plate=plate,
                  x_offset=offset,theme=cfg.get('member_theme','studio'),metrics=m,cfg=cfg)
    if cfg['_positioning']:
        image=draw_positioning_guide(image,lang)
    return image


def motion_sample(start,end,began,duration,new_entry,now):
    fraction=max(0.,min(1.,(now-began)/max(.001,duration)))
    if new_entry:
        t=fraction-1.;easing=1+2.1*t*t*t+1.1*t*t
    else:easing=1-(1-fraction)**3
    return (start+(end-start)*easing,
            min(1.,fraction*2.8) if new_entry else 1.,
            18*(1-fraction)**2 if new_entry else 0.)



def projected_resize_rect(bounds, edge, base_width, base_height, minimum=(320, 220), maximum=(4096, 4096), base_scale=None):
    """Constrain Win32 WM_SIZING's proposed RECT without fighting its message loop.

    Corner drags use continuous least-squares projection onto the original
    aspect ratio, NOT a horizontal/vertical axis selected on every message.
    The untouched opposite edge/corner stays anchored throughout the drag.
    This helper is pure and can be checked independently of the Win32 UI.
    """
    left, top, right, bottom=map(int,bounds)
    ow=max(1,int(base_width)); oh=max(1,int(base_height))
    nw=max(1,right-left); nh=max(1,bottom-top)
    if edge in (1,2):ratio=nw/ow
    elif edge in (3,6):ratio=nh/oh
    else:ratio=(ow*nw+oh*nh)/(ow*ow+oh*oh)
    low=max(minimum[0]/ow,minimum[1]/oh)
    high=min(maximum[0]/ow,maximum[1]/oh)
    if base_scale is not None:
        low=max(low,60/base_scale)
        high=min(high,400/base_scale)
    ratio=max(low,min(high,ratio))
    cw=round(ow*ratio);ch=round(oh*ratio)
    if edge in (1,4,7):left=right-cw
    else:right=left+cw
    if edge in (3,4,5):top=bottom-ch
    else:bottom=top+ch
    return (left,top,right,bottom),ratio


def resize_drag_preview(image, width, height, mode):
    """Fast transient draw: no font/layout/DB work while the mouse is held.

    Frame-only preserves original pixel font size; proportional scales the
    already-rendered RGBA pixels and receives a crisp redraw on mouse-up.
    """
    width=max(1,int(width));height=max(1,int(height))
    if mode=='proportional':
        return image.resize((width,height),Image.Resampling.BILINEAR)
    out=Image.new('RGBA',(width,height),(0,0,0,0))
    out.paste(image,(0,0))
    return out

def dpi_preserved_rect(suggested_rect, pixel_size):
    """Keep a user-sized overlay in *physical pixels* across DPI transitions.

    WM_DPICHANGED supplies a proposed position and an often DPI-rescaled size.
    The native member overlay already paints explicit per-pixel RGBA. Changing
    the rectangle size without a user resize would alter the window/card
    relationship and then accidentally persist it as an intentional resize.
    Preserve the proposed position (for pointer anchoring), NOT its size.
    """
    left,top,_,_=map(int,suggested_rect)
    width,height=map(int,pixel_size)
    return (left,top,left+max(1,width),top+max(1,height))


def completed_gesture_geometry(start_size,final_bounds,was_resized):
    """Determine persistable geometry without confusing move with resize.

    Real edge/corner WM_SIZING changes dimensions; WM_MOVING and automatic DPI
    changes never do. Position is always updated, but dimensions only after
    a user resize. This function does not modify the member font scale.
    """
    left,top,right,bottom=map(int,final_bounds)
    if was_resized:
        width,height=max(1,right-left),max(1,bottom-top)
    else:
        width,height=map(int,start_size)
    return {'width':width,'height':height,'x':left,'y':top}


class GeometryUpdates:
    """Keep the latest position and any unsaved user settings across polls."""
    def __init__(self):
        self.lock=threading.Lock()
        self.revision=0
        self.position=None
        self.patch={}

    def submit(self, geometry, resized, remember_size):
        with self.lock:
            self.revision+=1
            self.position={k:geometry[k] for k in ('x','y')}
            if resized and remember_size:
                self.patch.update(window_width=geometry['width'],window_height=geometry['height'])
            if resized and 'display_scale' in geometry:
                self.patch['display_scale']=geometry['display_scale']

    def pending(self):
        with self.lock:
            if self.position is not None:
                return self.revision,self.position.copy(),self.patch.copy()

    def acknowledge(self, revision):
        with self.lock:
            if self.revision==revision:
                self.position=None
                self.patch.clear()


# Win32 bindings are loaded only for actual Windows execution, keeping the
# drawing engine separately testable on any machine.
def win32_main(port, ready_file):
    import ctypes
    from ctypes import wintypes as w

    u32=ctypes.WinDLL('user32',use_last_error=True)
    try:
        dpi=u32.SetProcessDpiAwarenessContext
        dpi.argtypes=[ctypes.c_void_p];dpi.restype=ctypes.c_bool
        dpi(ctypes.c_void_p(-4))  # Per-monitor V2; child process only.
    except (AttributeError,OSError):pass
    gdi=ctypes.WinDLL('gdi32',use_last_error=True)
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    LRESULT=ctypes.c_ssize_t
    WNDPROC=ctypes.WINFUNCTYPE(LRESULT,w.HWND,w.UINT,w.WPARAM,w.LPARAM)
    class POINT(ctypes.Structure):_fields_=[('x',w.LONG),('y',w.LONG)]
    class SIZE(ctypes.Structure):_fields_=[('cx',w.LONG),('cy',w.LONG)]
    class MINMAXINFO(ctypes.Structure):_fields_=[('reserved',POINT),('maxsize',POINT),('maxpos',POINT),('minimum',POINT),('maximum',POINT)]
    class RECT(ctypes.Structure):_fields_=[('left',w.LONG),('top',w.LONG),('right',w.LONG),('bottom',w.LONG)]
    class BLENDFUNCTION(ctypes.Structure):_fields_=[('BlendOp',ctypes.c_ubyte),('BlendFlags',ctypes.c_ubyte),('SourceConstantAlpha',ctypes.c_ubyte),('AlphaFormat',ctypes.c_ubyte)]
    class BITMAPINFOHEADER(ctypes.Structure):_fields_=[('biSize',w.DWORD),('biWidth',w.LONG),('biHeight',w.LONG),('biPlanes',w.WORD),('biBitCount',w.WORD),('biCompression',w.DWORD),('biSizeImage',w.DWORD),('biXPelsPerMeter',w.LONG),('biYPelsPerMeter',w.LONG),('biClrUsed',w.DWORD),('biClrImportant',w.DWORD)]
    class BITMAPINFO(ctypes.Structure):_fields_=[('bmiHeader',BITMAPINFOHEADER),('bmiColors',w.DWORD*3)]
    class WNDCLASSEXW(ctypes.Structure):_fields_=[('cbSize',w.UINT),('style',w.UINT),('lpfnWndProc',WNDPROC),('cbClsExtra',ctypes.c_int),('cbWndExtra',ctypes.c_int),('hInstance',w.HINSTANCE),('hIcon',w.HICON),('hCursor',w.HANDLE),('hbrBackground',w.HBRUSH),('lpszMenuName',w.LPCWSTR),('lpszClassName',w.LPCWSTR),('hIconSm',w.HICON)]
    class MSG(ctypes.Structure):_fields_=[('hwnd',w.HWND),('message',w.UINT),('wParam',w.WPARAM),('lParam',w.LPARAM),('time',w.DWORD),('pt',POINT),('lPrivate',w.DWORD)]
    # Accurate pointer-sized function prototypes on 64-bit Windows.
    def fn(lib,name,args,ret):
        f=getattr(lib,name);f.argtypes=args;f.restype=ret;return f
    getrect=fn(u32,'GetWindowRect',[w.HWND,ctypes.POINTER(RECT)],w.BOOL)
    setpos=fn(u32,'SetWindowPos',[w.HWND,w.HWND,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.UINT],w.BOOL)
    dc_get=fn(u32,'GetDC',[w.HWND],w.HDC); dc_release=fn(u32,'ReleaseDC',[w.HWND,w.HDC],ctypes.c_int)
    compatible=fn(gdi,'CreateCompatibleDC',[w.HDC],w.HDC)
    dib=fn(gdi,'CreateDIBSection',[w.HDC,ctypes.POINTER(BITMAPINFO),w.UINT,ctypes.POINTER(ctypes.c_void_p),w.HANDLE,w.DWORD],w.HBITMAP)
    select=fn(gdi,'SelectObject',[w.HDC,w.HGDIOBJ],w.HGDIOBJ)
    deleteobj=fn(gdi,'DeleteObject',[w.HGDIOBJ],w.BOOL)
    deletedc=fn(gdi,'DeleteDC',[w.HDC],w.BOOL)
    layer=fn(u32,'UpdateLayeredWindow',[w.HWND,w.HDC,ctypes.POINTER(POINT),ctypes.POINTER(SIZE),w.HDC,ctypes.POINTER(POINT),w.DWORD,ctypes.POINTER(BLENDFUNCTION),w.DWORD],w.BOOL)
    reg=fn(u32,'RegisterClassExW',[ctypes.POINTER(WNDCLASSEXW)],w.ATOM)
    create=fn(u32,'CreateWindowExW',[w.DWORD,w.LPCWSTR,w.LPCWSTR,w.DWORD,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.HWND,w.HMENU,w.HINSTANCE,w.LPVOID],w.HWND)
    default_proc=fn(u32,'DefWindowProcW',[w.HWND,w.UINT,w.WPARAM,w.LPARAM],LRESULT)
    peekmsg=fn(u32,'GetMessageW',[ctypes.POINTER(MSG),w.HWND,w.UINT,w.UINT],ctypes.c_int)
    transmsg=fn(u32,'TranslateMessage',[ctypes.POINTER(MSG)],w.BOOL)
    dispatchmsg=fn(u32,'DispatchMessageW',[ctypes.POINTER(MSG)],LRESULT)
    showwindow=fn(u32,'ShowWindow',[w.HWND,ctypes.c_int],w.BOOL)
    set_timer=fn(u32,'SetTimer',[w.HWND,ctypes.c_size_t,w.UINT,w.LPVOID],ctypes.c_size_t)
    kill_timer=fn(u32,'KillTimer',[w.HWND,ctypes.c_size_t],w.BOOL)
    destroy=fn(u32,'DestroyWindow',[w.HWND],w.BOOL)
    postquit=fn(u32,'PostQuitMessage',[ctypes.c_int],None)
    postmessage=fn(u32,'PostMessageW',[w.HWND,w.UINT,w.WPARAM,w.LPARAM],w.BOOL)
    getmodule=fn(kernel,'GetModuleHandleW',[w.LPCWSTR],w.HMODULE)
    sysmetric=fn(u32,'GetSystemMetrics',[ctypes.c_int],ctypes.c_int)

    WM_DESTROY=2;WM_SIZE=5;WM_TIMER=0x113;WM_NCHITTEST=0x84;WM_NCCALCSIZE=0x83;WM_EXITSIZEMOVE=0x232
    WM_APP_STATE=0x8000+41
    WM_ENTERSIZEMOVE=0x231;WM_SIZING=0x214
    WM_DPICHANGED=0x02E0;WM_GETDPISCALEDSIZE=0x02E4
    WS_POPUP=0x80000000;WS_THICKFRAME=0x00040000
    EX_LAYERED=0x00080000;EX_TOOLWINDOW=0x00000080;EX_TOPMOST=0x00000008
    SW_SHOWNOACTIVATE=4;ULW_ALPHA=2;AC_SRC_ALPHA=1
    HWND_TOPMOST=w.HWND(-1);SWP_NOACTIVATE=0x0010;SWP_NOZORDER=0x0004;SWP_NOMOVE=0x0002
    HTCAPTION=2;HTLEFT=10;HTRIGHT=11;HTTOP=12;HTTOPLEFT=13;HTTOPRIGHT=14;HTBOTTOM=15;HTBOTTOMLEFT=16;HTBOTTOMRIGHT=17

    state={'cards':[],'preview':[],'settings':{'window_width':780,'window_height':480}}
    guard=threading.Lock();running=threading.Event();running.set();changed=threading.Event()
    viewport=[780,480];last_config_size=[None,None];last_draw_seq=[-1];frames={};prev_positions={}
    animations={};last_cards={};departing={};last_snapshot='';target_positions={};last_render=0.0;last_dimensions=(0,0);resize_time=0.;last_get=0.
    hwnd_box=[None];down_time=[0.]
    # A visible positioning hint lasts briefly so an empty fully-transparent
    # window is not mistaken for a failed launch. It never enters the archive.
    boot_until=time.monotonic()+10.0
    boot_visible=[None]
    pending_size=[None]
    sizing_origin=[None]
    sizing_scale=[None]
    # The UI mode is latched for ONE drag. The backend may update while the
    # user drags, but a stale saved size must never override the mouse.
    drag_active=[False]
    resize_active=[False]
    cfg_remember=[True]
    drag_image=[None]
    local_scale_override=[None]
    last_complete_image=[None]
    last_preview_at=[0.0]
    saved_geometry=[None]
    geometry_path=Path(__file__).resolve().parent/'config'/'member_window_geometry.json'
    try:saved_geometry[0]=json.loads(geometry_path.read_text(encoding='utf-8'))
    except (OSError,ValueError):pass
    geometry_updates=GeometryUpdates()
    ready_written=[False]
    fatal_error=[None]
    ready_path=Path(ready_file)
    def announce_ready():
        if ready_written[0]:return
        ready_path.parent.mkdir(parents=True,exist_ok=True)
        tmp=ready_path.with_suffix('.tmp')
        tmp.write_text(json.dumps({'pid':os.getpid(),'port':port,'drawn':True,'at':time.time()}),encoding='utf-8')
        os.replace(tmp,ready_path)
        ready_written[0]=True

    def dimensions():
        rc=RECT();getrect(hwnd_box[0],ctypes.byref(rc))
        return rc.right-rc.left,rc.bottom-rc.top,rc.left,rc.top

    def set_size(wdt,hgt):
        if not hwnd_box[0]:return
        setpos(hwnd_box[0],None,0,0,wdt,hgt,SWP_NOZORDER|SWP_NOMOVE|SWP_NOACTIVATE)

    def effective_settings(snapshot):
        config=dict(snapshot.get('settings') or {})
        if local_scale_override[0] is not None:
            if int(config.get('display_scale',100))==int(local_scale_override[0]):
                local_scale_override[0]=None  # backend acknowledged mouse-up
            else:
                config['display_scale']=local_scale_override[0]
        if sizing_scale[0] is not None:config['display_scale']=sizing_scale[0]
        return config

    def target_layout(data,width,height):
        cards=sorted(list(data.get('preview',[]))+list(data.get('cards',[])),key=lambda c:c.get('order',0))
        cfg=effective_settings(data)
        cfg['_positioning']=bool(data.get('positioning'))
        coords,_,_=_layout(width,height,cards,cfg)
        return {str(c.get('id','')):(y,m['height']) for c,m,y in coords}

    def present_image(im, px, py, w0, h0):
        """The only UpdateLayeredWindow callsite: accepted window geometry only."""
        if im.size!=(w0,h0):
            return  # transient system geometry outside supported paint bounds
        buf=im.tobytes('raw','BGRa')
        sdc=dc_get(None);mdc=compatible(sdc)
        bmi=BITMAPINFO();bmi.bmiHeader.biSize=ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth=w0;bmi.bmiHeader.biHeight=-h0
        bmi.bmiHeader.biPlanes=1;bmi.bmiHeader.biBitCount=32;bmi.bmiHeader.biCompression=0
        bits=ctypes.c_void_p();bmp=dib(mdc,ctypes.byref(bmi),0,ctypes.byref(bits),None,0)
        oldbmp=None
        try:
            if bmp and bits.value:
                oldbmp=select(mdc,bmp)
                ctypes.memmove(bits.value,buf,len(buf))
                dest=POINT(px,py);size=SIZE(w0,h0);pixel=POINT(0,0)
                blend=BLENDFUNCTION(0,0,255,AC_SRC_ALPHA)
                painted=bool(layer(hwnd_box[0],None,ctypes.byref(dest),ctypes.byref(size),mdc,ctypes.byref(pixel),0,ctypes.byref(blend),ULW_ALPHA))
                err=ctypes.get_last_error() if not painted else 0
            else:painted=False;err=ctypes.get_last_error()
        finally:
            if oldbmp:select(mdc,oldbmp)
            if bmp:deleteobj(bmp)
            if mdc:deletedc(mdc)
            if sdc:dc_release(None,sdc)
        if not painted:raise OSError(f'UpdateLayeredWindow failed (Win32 error {err})')
        announce_ready()

    motion_last_frame=False

    def repaint(force=False):
        nonlocal motion_last_frame
        nonlocal last_snapshot,last_render,last_dimensions,target_positions,last_cards
        now=time.monotonic();w0,h0,px,py=dimensions()
        if w0<16 or h0<16:return
        viewport[:]=[w0,h0]
        if resize_active[0] and drag_image[0] is not None:
            # Rendering full text/layout on every WM_SIZE was the major source
            # of pointer lag. WM_SIZING changes only its candidate RECT;
            # one 40 ms timer tick paints a cheap snapshot preview.
            if not force and now-last_preview_at[0]<.050:return
            last_preview_at[0]=now
            mode=sizing_origin[0][3] if sizing_origin[0] else 'frame'
            present_image(resize_drag_preview(drag_image[0],w0,h0,mode),px,py,w0,h0)
            return
        with guard:snapshot=dict(state)
        # Both the transient drag scale and the post-release local override
        # must be included. Using backend settings here created an old/new
        # font-scale flash at WM_EXITSIZEMOVE until the settings POST returned.
        snapshot['settings']=effective_settings(snapshot)
        visual_state=(snapshot.get('cards'),snapshot.get('preview'),snapshot['settings'],snapshot.get('positioning'))
        current_cards=snapshot.get('preview',[])+snapshot.get('cards',[])
        show_boot_hint=not current_cards and not snapshot.get('positioning') and now<boot_until
        snapshot_changed=(visual_state!=last_snapshot or (w0,h0)!=last_dimensions
                          or show_boot_hint!=boot_visible[0])
        boot_visible[0]=show_boot_hint
        last_dimensions=(w0,h0)
        if snapshot_changed:
            last_snapshot=visual_state
            new_targets=target_layout(snapshot,w0,h0)
            ms=max(120,min(2000,int(snapshot.get('settings',{}).get('scroll_animation_ms',520))))/1000.
            for key,(y,height_card) in new_targets.items():
                if key not in animations:
                    start_y=y+(32 if snapshot.get('settings',{}).get('scroll_direction')!='down' else -32)
                    animations[key]=(start_y,y,now,ms,True)
                elif abs(animations[key][1]-y)>1:
                    old=animations[key]
                    progress=min(1,(now-old[2])/max(.001,old[3]))
                    current=old[0]+(old[1]-old[0])*(1-(1-progress)**3)
                    animations[key]=(current,y,now,ms,False)
            current_cards={str(c.get('id','')):c for c in snapshot.get('preview',[])+snapshot.get('cards',[])}
            for key in list(animations):
                if key not in new_targets:
                    old_y=animations[key][1]
                    if key in last_cards:departing[key]=(last_cards[key],old_y,now,ms)
                    animations.pop(key,None)
            for key in current_cards:departing.pop(key,None)
            last_cards=current_cards
            target_positions=new_targets
        in_motion=False;animated={}
        for key,(*anim,) in animations.items():
            start,end,began,duration,*extra=anim
            new_entry=bool(extra and extra[0])
            fraction=max(0.,min(1.,(now-began)/max(.001,duration)))
            animated[key]=motion_sample(start,end,began,duration,new_entry,now)
            in_motion |= fraction<1
        # Animate removals as a short fade / slide, never clip the other cards.
        for key,(card,old_y,began,duration) in list(departing.items()):
            if now-began>=duration:departing.pop(key,None)
            else:in_motion=True
        if not force and not snapshot_changed and not in_motion and not motion_last_frame and last_render>0:return
        motion_last_frame=in_motion
        im=Image.new('RGBA',(w0,h0)) if departing else None
        for key,(card,old_y,began,duration) in departing.items():
            fraction=max(0,min(1,(now-began)/duration))
            cfg=snapshot.get('settings',{});lang=cfg.get('language','ja')
            if lang not in ('zh','ja','en'):lang='ja'
            bg=max(0,min(1,float(cfg.get('active_background_opacity',0))/100))
            text=max(0,min(1,float(cfg.get('active_content_opacity',100))/100))
            direction=1 if cfg.get('scroll_direction')=='down' else -1
            sc=max(.6,min(4.,float(cfg.get('display_scale',100))/100))
            draw_card(im,card,old_y+direction*fraction*24,w0,sc,bg,text,lang,opacity=1-fraction,
                      text_plate=max(0,min(1,float(cfg.get('text_plate_opacity',82))/100)),
                      x_offset=-22*fraction,theme=cfg.get('member_theme','studio'),cfg=cfg)
        im=render_image(w0,h0,snapshot,animated,background=im)
        if show_boot_hint:
            # The transparent window has no Chrome frame. This small temporary
            # drag handle provides an obvious visual proof that the window exists.
            painter=ImageDraw.Draw(im,'RGBA')
            label='透明投屏已打开 / Drag to move'
            painter.rounded_rectangle((12,12,min(w0-10,320),58),radius=10,
                                      fill=(24,55,89,215),outline=(105,200,255,245),width=2)
            unicode_text.draw_text(painter,(22,25),label,14,'zh',False,(255,255,255,255))
        # Only accepted WM_SIZE/window geometry is ever presented.
        present_image(im,px,py,w0,h0)
        last_complete_image[0]=im
        last_render=now

    def window_proc(hwnd,msg,wp,lp):
        try:
            if msg==WM_DESTROY:
                running.clear();kill_timer(hwnd,1);postquit(0);return 0
            if msg==0x24:  # WM_GETMINMAXINFO, physical pixel layout limits.
                mm=ctypes.cast(lp,ctypes.POINTER(MINMAXINFO)).contents
                mm.minimum.x=320;mm.minimum.y=220;mm.maximum.x=4096;mm.maximum.y=4096
                return 0
            if msg==WM_NCCALCSIZE:
                return 0
            if msg==WM_GETDPISCALEDSIZE:
                # PMv2 sends this BEFORE WM_DPICHANGED. Windows' suggested
                # physical size must not silently resize a free-positioned
                # broadcast overlay when moving between different-DPI screens.
                cw,ch,_,_=dimensions()
                proposed=ctypes.cast(lp,ctypes.POINTER(SIZE)).contents
                proposed.cx=cw;proposed.cy=ch
                return 1
            if msg==WM_DPICHANGED:
                # Explicitly handle cross-monitor DPI: accept Windows' new
                # pointer-anchored *position*, but keep original pixel width,
                # height, content scale and typography. Only WM_SIZING is a
                # deliberate user resize. Do not persist/POST any geometry here.
                cw,ch,_,_=dimensions()
                suggested=ctypes.cast(lp,ctypes.POINTER(RECT)).contents
                new_rect=dpi_preserved_rect((suggested.left,suggested.top,suggested.right,suggested.bottom),(cw,ch))
                setpos(hwnd,None,new_rect[0],new_rect[1],cw,ch,SWP_NOZORDER|SWP_NOACTIVATE)
                if not drag_active[0]:repaint(force=True)
                return 0
            if msg==WM_NCHITTEST:
                rc=RECT();getrect(hwnd,ctypes.byref(rc))
                x=(int(lp)&0xffff);y=(int(lp)>>16)&0xffff
                if x>=32768:x-=65536
                if y>=32768:y-=65536
                left=x-rc.left;right=rc.right-x;top=y-rc.top;bottom=rc.bottom-y
                border=16  # physical px: 9px was nearly impossible to grab
                corner=28  # generous diagonal-corner hit target
                if top<corner and left<corner:return HTTOPLEFT
                if top<corner and right<corner:return HTTOPRIGHT
                if bottom<corner and left<corner:return HTBOTTOMLEFT
                if bottom<corner and right<corner:return HTBOTTOMRIGHT
                if top<border:return HTTOP
                if bottom<border:return HTBOTTOM
                if left<border:return HTLEFT
                if right<border:return HTRIGHT
                return HTCAPTION  # Drag a visible message card to reposition.
            if msg==WM_ENTERSIZEMOVE:
                width0,height0,_,_=dimensions()
                with guard:cfg0=dict(state.get('settings') or {})
                cfg_remember[0]=cfg0.get('remember_window_size',True)
                drag_active[0]=True;resize_active[0]=False
                drag_image[0]=last_complete_image[0]
                sizing_origin[0]=(width0,height0,int(effective_settings({'settings':cfg0}).get('display_scale',100)),cfg0.get('resize_mode','frame'))
                return 0
            if msg==WM_SIZING and sizing_origin[0] is not None:
                resize_active[0]=True
                oldw,oldh,oldscale,mode=sizing_origin[0]
                if mode=='proportional' and oldw>0 and oldh>0:
                    rect=ctypes.cast(lp,ctypes.POINTER(RECT)).contents
                    proposed=(rect.left,rect.top,rect.right,rect.bottom)
                    result,relative=projected_resize_rect(proposed,int(wp),oldw,oldh,base_scale=oldscale)
                    rect.left,rect.top,rect.right,rect.bottom=result
                    sizing_scale[0]=max(60,min(400,round(oldscale*relative)))
                    return 1
                return 0  # system owns the proposed rectangle in frame mode
            if msg==WM_EXITSIZEMOVE:
                wdt,hgt,left,top=dimensions()
                resized=resize_active[0]
                before=sizing_origin[0]
                initial_size=(before[0],before[1]) if before else (wdt,hgt)
                saved_geometry[0]=completed_gesture_geometry(initial_size,(left,top,left+wdt,top+hgt),resized)
                # Some Windows DPI paths report a size change without an edge
                # WM_SIZING. A plain move must preserve pre-move dimensions.
                if not resized and (wdt,hgt)!=initial_size:
                    set_size(*initial_size)
                    wdt,hgt,left,top=dimensions()
                    saved_geometry[0]['x']=left;saved_geometry[0]['y']=top
                if resized and sizing_origin[0] and sizing_origin[0][3]=='proportional':
                    oldw,oldh,oldscale,_=sizing_origin[0]
                    # Keep the final live scale until the backend settings POST
                    # acknowledges it; otherwise there is a visible old/new flash.
                    final_scale=max(60,min(400,round(oldscale*wdt/max(1,oldw))))
                    saved_geometry[0]['display_scale']=final_scale
                    local_scale_override[0]=final_scale
                sizing_scale[0]=None;sizing_origin[0]=None
                drag_active[0]=False;resize_active[0]=False;drag_image[0]=None
                pending_size[0]=None  # mouse geometry wins over stale server size
                geometry_updates.submit(saved_geometry[0],resized,cfg_remember[0])
                repaint(force=True)  # full crisp reflow after drag, once
                return 0
            if msg==WM_APP_STATE and pending_size[0] is not None and not drag_active[0]:
                requested=pending_size[0];pending_size[0]=None
                if tuple(requested)!=dimensions()[:2]:set_size(*requested)
            if msg==WM_TIMER or msg==WM_APP_STATE or msg==WM_SIZE:
                if msg==WM_TIMER and not running.is_set():
                    destroy(hwnd);return 0
                if msg==WM_SIZE and drag_active[0]:return 0  # timer-coalesced preview
                if drag_active[0] and not resize_active[0] and msg==WM_APP_STATE:return 0
                repaint();return 0
        except Exception as exc:
            log=Path(__file__).resolve().parent/'logs'/'member_native_window_errors.log'
            try:
                log.parent.mkdir(exist_ok=True)
                with log.open('a',encoding='utf-8') as f:
                    import traceback;f.write(traceback.format_exc()+'\n')
            except OSError:pass
            if True:  # Drawing failure is terminal and must reach operator status.
                # Fail closed instead of reporting a process that is alive but
                # has never managed to draw a transparent pixel frame.
                fatal_error[0]=exc
                running.clear()
                postquit(1)
                return 0
        return default_proc(hwnd,msg,wp,lp)

    class_name=f'TLC_NativeMember_{os.getpid()}'
    cb=WNDPROC(window_proc)
    hinst=getmodule(None)
    wc=WNDCLASSEXW(ctypes.sizeof(WNDCLASSEXW),0,cb,0,0,hinst,None,None,None,None,class_name,None)
    if not reg(ctypes.byref(wc)):
        raise OSError('RegisterClassExW failed: '+str(ctypes.get_last_error()))
    startw,starth=780,480
    x=max(20,sysmetric(0)-startw-80);y=max(20,sysmetric(1)//3)
    saved=saved_geometry[0]
    if isinstance(saved,dict):
        try:
            vx,vy=sysmetric(76),sysmetric(77);vw,vh=sysmetric(78),sysmetric(79)
            x=max(vx,min(vx+max(320,vw)-80,int(saved['x'])))
            y=max(vy,min(vy+max(220,vh)-80,int(saved['y'])))
        except (KeyError,ValueError,TypeError):pass
    hwnd=create(EX_LAYERED|EX_TOOLWINDOW|EX_TOPMOST,class_name,f'TLC Native Member {port}',
                WS_POPUP|WS_THICKFRAME,x,y,startw,starth,None,None,hinst,None)
    if not hwnd:raise OSError('CreateWindowExW failed: '+str(ctypes.get_last_error()))
    hwnd_box[0]=hwnd
    # The overlay starts truly clear even before the first HTTP response.
    set_timer(hwnd,1,40,None)
    showwindow(hwnd,SW_SHOWNOACTIVATE)
    setpos(hwnd,HWND_TOPMOST,0,0,0,0,SWP_NOACTIVATE|SWP_NOMOVE|0x0001)

    def poll():
        failure_start=None
        last_reported_size=(0,0)
        while running.is_set():
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/member/native/frame',timeout=.65) as res:
                    data=json.load(res)
                failure_start=None
                update=geometry_updates.pending()
                if update:
                    revision,position,settings_patch=update
                    from atomic_io import atomic_json_write
                    atomic_json_write(geometry_path,position)
                    if settings_patch:
                        payload=json.dumps(settings_patch).encode('utf-8')
                        req=urllib.request.Request(f'http://127.0.0.1:{port}/api/member/settings',data=payload,
                            headers={'Content-Type':'application/json','X-TLC-Control-Token':os.environ.get('TLC_MEMBER_CONTROL_TOKEN','')},method='POST')
                        with urllib.request.urlopen(req,timeout=.65) as res:res.read()
                    geometry_updates.acknowledge(revision)
                # Manual resizing must reduce the backend visible-card count;
                # otherwise invisible cards could expire without being shown.
                current_size=tuple(viewport)
                if not drag_active[0] and current_size!=(0,0) and current_size!=last_reported_size:
                    try:
                        payload=json.dumps({'width':current_size[0],'height':current_size[1]}).encode('utf-8')
                        req=urllib.request.Request(f'http://127.0.0.1:{port}/api/member/native/viewport',
                            data=payload,headers={'Content-Type':'application/json','X-TLC-Control-Token':os.environ.get('TLC_MEMBER_CONTROL_TOKEN','')},method='POST')
                        with urllib.request.urlopen(req,timeout=.35) as res:res.read(256)
                        last_reported_size=current_size
                    except (OSError,ValueError):pass
                if time.time()-float(data.get('emitted_at',time.time()))>15:
                    # The hidden browser engine has closed or stalled. Never
                    # leave a stale VIP card permanently visible on the screen.
                    data={**data,'cards':[],'preview':[],'seq':str(data.get('seq'))+'stale'}
                requested=None
                with guard:
                    previous=state.get('seq',-1)
                    if data.get('seq')!=previous:
                        state.clear();state.update(data)
                        requested=(int(data.get('settings',{}).get('window_width',780)),int(data.get('settings',{}).get('window_height',480)))
                        sizechanged=requested!=tuple(last_config_size)
                        if sizechanged:last_config_size[:]=requested
                if requested is not None:
                    # CRITICAL: SetWindowPos synchronously dispatches WM_SIZE,
                    # which calls repaint() and takes guard. Never hold guard.
                    if sizechanged and not drag_active[0]:pending_size[0]=requested
                    postmessage(hwnd_box[0],WM_APP_STATE,0,0)
            except Exception:
                if failure_start is None:failure_start=time.monotonic()
                if time.monotonic()-failure_start>12:
                    running.clear();postmessage(hwnd_box[0],WM_APP_STATE,0,0);break
            time.sleep(.15)
    threading.Thread(target=poll,daemon=True,name='TLC-Member-Native-Feed').start()
    msg=MSG()
    result=peekmsg(ctypes.byref(msg),None,0,0)
    while result>0:
        transmsg(ctypes.byref(msg));dispatchmsg(ctypes.byref(msg))
        result=peekmsg(ctypes.byref(msg),None,0,0)
    running.clear()
    try:ready_path.unlink(missing_ok=True)
    except OSError:pass
    if fatal_error[0] is not None:
        raise RuntimeError('透明窗口绘制失败: '+str(fatal_error[0])) from fatal_error[0]
    if result==-1:
        raise OSError('GetMessageW failed: '+str(ctypes.get_last_error()))
    return 0


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--port',type=int,default=0)
    p.add_argument('--render-test',type=str,default='')
    p.add_argument('--ready-file',type=str,default='')
    args=p.parse_args()
    if args.render_test:
        sample={'cards':[{'id':'sample1','name':'🍓 優翔っち','tags':['Lv35'],
            'lines':['好久没来了！上次是15天前','以前来过23场直播，今天第2次进来']}],
            'settings':{'language':'zh','active_background_opacity':0,'active_content_opacity':100}}
        render_image(680,340,sample).save(args.render_test)
        return 0
    if sys.platform!='win32':raise RuntimeError('Native transparent overlay requires Windows')
    if not 1<=args.port<=65535:raise ValueError('valid localhost port required')
    if not args.ready_file:raise ValueError('ready marker path required')
    return win32_main(args.port,args.ready_file)

if __name__=='__main__':
    try:
        raise SystemExit(main())
    except Exception:
        import traceback
        path=Path(__file__).resolve().parent/'logs'/'member_native_startup_error.log'
        try:
            path.parent.mkdir(parents=True,exist_ok=True)
            with path.open('a',encoding='utf-8') as f:f.write(traceback.format_exc()+'\n')
        except OSError:pass
        raise

