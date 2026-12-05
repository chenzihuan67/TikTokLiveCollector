"""Unicode-safe native member nickname text: preserve graphemes and select font fallback.

No package dependencies beyond Pillow. Windows bundled Segoe UI Emoji / Symbol,
Microsoft YaHei and Yu Gothic are used when installed, without copying fonts.
Original nicknames are never rewritten or transliterated.
"""
from __future__ import annotations
from functools import lru_cache
from pathlib import Path
import bisect
import os
import struct
import unicodedata

from PIL import ImageFont, Image, ImageDraw

ZWJ = '\u200d'
VARIATION = {'\ufe0e', '\ufe0f'}


def graphemes(text):
    """Split common Unicode extended grapheme clusters without optional regex.

    Handles marks, emoji modifiers, ZWJ sequences, regional-indicator flags,
    keycaps, tags, and CRLF. Critical: never wrap between an emoji and its VS16.
    """
    chars = iter(str(text))
    result = []
    prev_ri = 0
    for ch in chars:
        cp = ord(ch)
        ri = 0x1F1E6 <= cp <= 0x1F1FF
        join = bool(result) and (ch == ZWJ or result[-1].endswith(ZWJ))
        marks = (unicodedata.combining(ch) != 0 or unicodedata.category(ch) in ('Mn','Mc','Me') or
                 ch in VARIATION or 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F)
        # Flags pair successive regional indicators, never split a pair.
        if ri and prev_ri % 2 == 1:
            join = True
        if result and (join or marks or (result[-1] == '\r' and ch == '\n')):
            result[-1] += ch
        else:
            result.append(ch)
        prev_ri = (prev_ri + 1 if ri else 0)
    return result


def truncate(text, max_clusters):
    groups=graphemes(str(text or ''))
    return ''.join(groups[:max(0,int(max_clusters))])


def _u16(buf,pos):return struct.unpack_from('>H',buf,pos)[0]
def _u32(buf,pos):return struct.unpack_from('>I',buf,pos)[0]

@lru_cache(maxsize=48)
def _coverage(font_path):
    """Read only TrueType/OpenType cmap; cache compact Unicode intervals.

    This avoids shipping fontTools or relying on OS font discovery APIs.
    A missing/unsupported cmap is handled by a safe fallback font.
    """
    try:
        b=Path(font_path).read_bytes()
        sfnt=_u32(b,12) if b[:4]==b'ttcf' else 0
        tables={}
        for p in range(sfnt+12,sfnt+12+16*_u16(b,sfnt+4),16):
            tag=b[p:p+4]
            tables[tag]=(_u32(b,p+8),_u32(b,p+12))
        if b'cmap' not in tables:return None
        cmap,span=tables[b'cmap'];count=_u16(b,cmap+2)
        candidates=[]
        for p in range(cmap+4,cmap+4+8*count,8):
            platform,encoding,offset=_u16(b,p),_u16(b,p+2),_u32(b,p+4)
            q=cmap+offset
            if q>=len(b):continue
            fmt=_u16(b,q)
            if fmt not in (4,12):continue
            if platform==3 and encoding==10:weight=5
            elif platform==0:weight=4
            elif platform==3 and encoding==1:weight=3
            else:continue
            candidates.append((weight,fmt,q))
        if not candidates:return None
        # Prefer UCS-4 maps to catch emoji, supplementary CJK and stylized letters.
        candidates.sort(key=lambda a:(a[1]==12,a[0]),reverse=True)
        _,fmt,q=candidates[0]
        ranges=[]
        if fmt==12:
            n=min(_u32(b,q+12),150000)
            for i in range(n):
                s,e,g=struct.unpack_from('>III',b,q+16+12*i)
                if s<=e and (g or s!=0):ranges.append((s,e))
        else:
            n=_u16(b,q+6)//2
            starts=q+16+2*n
            deltas=starts+2*n;offsets=deltas+2*n
            for i in range(n):
                end=_u16(b,q+14+2*i);start=_u16(b,starts+2*i)
                delta=_u16(b,deltas+2*i);offset=_u16(b,offsets+2*i)
                run=None
                for cp in range(start,min(end,65534)+1):
                    if offset:
                        pos=offsets+2*i+offset+2*(cp-start)
                        glyph=_u16(b,pos)
                        if glyph:glyph=(glyph+delta)&65535
                    else:glyph=(cp+delta)&65535
                    if glyph and run is None:run=cp
                    if not glyph and run is not None:ranges.append((run,cp-1));run=None
                if run is not None:ranges.append((run,min(end,65534)))
        if not ranges:return None
        ranges.sort()
        merged=[]
        for s,e in ranges:
            if merged and s<=merged[-1][1]+1:merged[-1]=(merged[-1][0],max(e,merged[-1][1]))
            else:merged.append((s,e))
        return tuple(merged)
    except (OSError,IndexError,ValueError,struct.error,OverflowError):return None


@lru_cache(maxsize=48)
def _coverage_starts(path):
    coverage=_coverage(path)
    return tuple(start for start,_ in coverage) if coverage else ()


def _supported(f,group):
    path=getattr(f,'path',None)
    coverage=_coverage(str(path)) if path else None
    if coverage is None:return True  # Do not crash when an OS font lacks readable cmap.
    starts=_coverage_starts(str(path))
    for ch in group:
        cp=ord(ch)
        # Format/shaping controls are not ordinary glyphs.
        if ch==ZWJ or ch in VARIATION or cp in (0x200c,0x20e3) or 0xE0020<=cp<=0xE007F:
            continue
        if ch.isspace():continue
        j=bisect.bisect_right(starts,cp)-1
        if j<0 or coverage[j][1]<cp:return False
    return True


def _emoji(group):
    return ('\ufe0f' in group or ZWJ in group or
            any(0x1F000<=ord(ch)<=0x1FAFF for ch in group))


def _preferred(lang,bold):
    if lang=='zh':common=['msyhbd.ttc' if bold else 'msyh.ttc','simsun.ttc','YuGothB.ttc' if bold else 'YuGothR.ttc']
    elif lang=='ja':common=['YuGothB.ttc' if bold else 'YuGothR.ttc','meiryob.ttc' if bold else 'meiryo.ttc','msyh.ttc']
    else:common=['segoeuib.ttf' if bold else 'segoeui.ttf','arialbd.ttf' if bold else 'arial.ttf','msyh.ttc']
    return common


class BitmapFace:
    """Scale fixed-strike color emoji without replacing the nickname text."""
    def __init__(self,path,size):
        self.source=ImageFont.truetype(str(path),109)
        self.path=str(path);self.size=size;self.ratio=size/109
    def getlength(self,text):return self.source.getlength(text)*self.ratio

@lru_cache(maxsize=128)
def _font_faces(size,lang,bold):
    root=Path(os.environ.get('WINDIR','C:/Windows'))/'Fonts'
    names=_preferred(lang,bold)+[
        'seguiemj.ttf','seguisym.ttf','segoeui.ttf','msyh.ttc','YuGothR.ttc',
        'meiryo.ttc','simsunb.ttf','mingliu.ttc','cambria.ttc','arialuni.ttf',
        'tahoma.ttf','leelawui.ttf','nirmala.ttf','malgun.ttf','arial.ttf',
    ]
    faces=[]
    for name in dict.fromkeys(names):
        path=root/name
        if not path.is_file():continue
        try:faces.append((name,ImageFont.truetype(str(path),size=int(size))))
        except (OSError,ValueError):continue
    if not faces:
        for fallback in (('/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc' if bold else '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'),'DejaVuSans.ttf','/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf','/usr/share/fonts/truetype/noto/NotoSansSymbols2-Regular.ttf'):
            try:faces.append((fallback,ImageFont.truetype(fallback,size=int(size))))
            except (OSError,ValueError):continue
    emoji=Path('/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf')
    if os.name!='nt' and emoji.exists():
        try:faces.append(('seguiemj.ttf',BitmapFace(emoji,int(size))))
        except (OSError,ValueError):pass
    if not faces:faces.append(('builtin',ImageFont.load_default()))
    return tuple(faces)


def primary_font(size,lang='ja',bold=False):
    return _font_faces(max(9,int(size)),lang,bool(bold))[0][1]


@lru_cache(maxsize=16384)
def _face_for(group,size,lang,bold):
    faces=_font_faces(max(9,int(size)),lang,bool(bold))
    if _emoji(group):
        faces=tuple(sorted(faces,key=lambda a:0 if a[0]=='seguiemj.ttf' else 1))
    else:
        # An ordinary text symbol should prefer Segoe UI Symbol rather than tofu.
        symbols=all(unicodedata.category(c)[0] in 'SM' for c in group if not c.isspace())
        if symbols:faces=tuple(sorted(faces,key=lambda a:0 if a[0]=='seguisym.ttf' else 1))
    for name,face in faces:
        if _supported(face,group):return face,(name=='seguiemj.ttf' and _emoji(group))
    return faces[0][1],False


@lru_cache(maxsize=4096)
def runs(text,size,lang='ja',bold=False):
    """Group adjacent graphemes with the same font to keep shaping/kerning."""
    result=[]
    for group in graphemes(str(text)):
        face,color=_face_for(group,size,lang,bold)
        key=(id(face),color)
        if result and result[-1][3]==key:
            result[-1]=(result[-1][0]+group,face,color,key)
        else:result.append((group,face,color,key))
    return [(s,f,c) for s,f,c,_ in result]


@lru_cache(maxsize=16384)
def _width(text,size,lang,bold):
    return sum(face.getlength(part) for part,face,_ in runs(text,size,lang,bold))


def text_width(draw,text,size,lang='ja',bold=False):
    return _width(str(text),int(size),lang,bool(bold))


def draw_text(draw,xy,text,size,lang='ja',bold=False,fill=(255,255,255,255),stroke_width=0,stroke_fill=None):
    x,y=xy
    stroke_width=max(0,int(stroke_width))
    extra={'stroke_width':stroke_width,'stroke_fill':stroke_fill} if stroke_width else {}
    baseline=y+size
    for part,face,color in runs(text,size,lang,bold):
        if isinstance(face,BitmapFace):
            box=face.source.getbbox(part,anchor='lt')
            tile=Image.new('RGBA',(max(1,round(face.source.getlength(part))+4),max(1,box[3]+4)))
            ImageDraw.Draw(tile).text((0,0),part,font=face.source,embedded_color=True,anchor='lt',fill=fill)
            tile=tile.resize((max(1,round(tile.width*face.ratio)),max(1,round(tile.height*face.ratio))),Image.Resampling.LANCZOS)
            if len(fill)==4 and fill[3]!=255:
                tile.putalpha(tile.getchannel('A').point(lambda a:round(a*fill[3]/255)))
            draw._image.alpha_composite(tile,(round(x),round(y)))
        elif color:
            try:draw.text((x,baseline),part,font=face,anchor='ls',fill=fill,embedded_color=True,**extra)
            except (OSError,ValueError,TypeError):draw.text((x,baseline),part,font=face,anchor='ls',fill=fill,**extra)
        else:draw.text((x,baseline),part,font=face,anchor='ls',fill=fill,**extra)
        x+=face.getlength(part)
    return x


def wrap_text(draw,text,size,width,maxlines=2,lang='ja',bold=False,continuation_width=None):
    parts=graphemes(str(text or '').replace('\r',' ').replace('\n',' '))
    if not parts:return []
    # Common Japanese line-start/line-end prohibitions; never split a grapheme.
    opening='（［｛「『【〈《〔〖〘〚‘“'
    closing='、。，．・？！：；）］｝」』】〉》〕〗〙〛’”'
    lines=[]
    start=0
    while start<len(parts) and len(lines)<maxlines:
        end=start+1
        while end<len(parts) and text_width(draw,''.join(parts[start:end+1]),size,lang,bold)<=width:
            end+=1
        if lang in ('ja','zh') and end<len(parts):
            cut=end
            while cut>start+1 and (parts[cut][0] in closing or parts[cut-1][-1] in opening):
                cut-=1
            if parts[cut][0] not in closing and parts[cut-1][-1] not in opening:
                end=cut
        if end<len(parts) and parts[end-1].isascii() and parts[end-1].isalnum() and parts[end].isascii() and parts[end].isalnum():
            cut=end
            while cut>start and parts[cut-1].isascii() and parts[cut-1].isalnum():
                cut-=1
            if cut>start and (lang not in ('ja','zh') or parts[cut-1][-1] not in opening):
                end=cut
        line=parts[start:end]
        if len(lines)+1==maxlines and end<len(parts):
            while line and (text_width(draw,''.join(line)+'…',size,lang,bold)>width or line[-1][-1] in opening):
                line.pop()
            line.append('…')
        lines.append(''.join(line))
        start=end
        if continuation_width is not None:width=continuation_width
    return lines
