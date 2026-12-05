"""Member-facing projection config and lightweight read-only event extraction.

No second process or collector socket; Chrome popup reads the existing local HTTP
server.  The event feed is derived from already-parsed live events and is never
written back into archived history.
"""
from __future__ import annotations
import json
import re
import os
from pathlib import Path
import threading
import time
import sys
import uuid
import member_unicode

BASE=Path(__file__).resolve().parent
SETTINGS=BASE/'config'/'member_projection.json'
LOCK=threading.RLock()
ALLOWED_TRIGGER_KINDS=frozenset({'join','comment','emote_chat','gift','like','share','follow','treasure_box'})
DEFAULT={
 'name_font_size':28,'meta_font_size':16,'body_font_size':19,
 'name_color':'#ffffff','meta_color':'#bcd3dc','body_color':'#ebf0f6',
 'text_style':'standard',
 'language':'ja','min_user_level':25,'enable_fan_level':False,
 'min_fan_level':10,'level_logic':'or','use_historical_level':False,
 'show_previous_time':True,'show_previous_stats':True,
 'show_user_level':True,'show_fan_level':False,'show_first_event':True,
 'show_unknown_history':True,
 'long_absence_days':14,'frequent_window_days':30,'frequent_min_sessions':4,
 'category_unrecorded':True,'category_long_absence':True,'category_frequent':True,'category_returning':True,
 'show_interaction_sessions':False,'show_first_observed':False,
 'show_recent_frequency':True,'show_total_frequency':True,'show_mca_object':False,'show_mca_activity':False,'show_category':True,'show_frequency':True,'show_last_comment':False,
 'history_timeout_seconds':5,'history_failure_mode':'suppress',
 'trigger_kinds':['join'], # event types that can create a projection card
 'repeat_joins':True,'duplicate_join_seconds':2,
 'repeat_on_trigger':False,'repeat_cooldown_seconds':60,
 'duration_seconds':12,'max_cards':3,'refresh_on_activity':True,
 'duration_rules':[{'level':40,'seconds':24},{'level':35,'seconds':18},{'level':25,'seconds':12}],
 'scroll_direction':'down','scroll_animation_ms':560,'scroll_gap_px':12,'member_theme':'studio',
 'window_width':780,'window_height':480,'display_scale':100,
 'concise_alerts':False,'resize_mode':'frame','card_extra_height':0,'card_body_lines':3,'card_name_lines':2,
 'remember_window_size':True,
 'idle_window_opacity':100,'idle_background_opacity':0,'idle_content_opacity':100,
 'active_window_opacity':100,'active_background_opacity':94,'active_content_opacity':100,
 'text_plate_opacity':82,
}

def get_settings():
    with LOCK:
        try:
            saved=json.loads(SETTINGS.read_text(encoding='utf-8-sig'))
        except FileNotFoundError:return dict(DEFAULT,concise_alerts=True,show_previous_time=False,show_previous_stats=False,show_unknown_history=False)
        except (OSError,ValueError):saved={}
        return dict(DEFAULT,**{k:v for k,v in saved.items() if k in DEFAULT}) if isinstance(saved,dict) else dict(DEFAULT)

def save_settings(request):
    # Serialize the full read/modify/write, including native geometry updates.
    with LOCK:return _save_settings(request)

def _save_settings(request):
    if not isinstance(request,dict):raise ValueError('invalid settings')
    new=get_settings()
    for k,old in DEFAULT.items():
        if k not in request:continue
        v=request[k]
        if k=='duration_rules':
            if not isinstance(v,list) or len(v)>8:raise ValueError('duration rules must be up to 8 rows')
            levels=set();normal=[]
            for row in v:
                if not isinstance(row,dict) or set(row)!={'level','seconds'}:raise ValueError('invalid duration rule')
                if isinstance(row['level'],bool) or isinstance(row['seconds'],bool):raise ValueError('invalid duration rule')
                try: level,seconds=int(row['level']),int(row['seconds'])
                except (ValueError,TypeError,OverflowError):raise ValueError('invalid duration rule')
                if not (0<=level<=100 and 2<=seconds<=120) or level in levels:raise ValueError('invalid/duplicate duration rule')
                levels.add(level);normal.append({'level':level,'seconds':seconds})
            v=sorted(normal,key=lambda x:-x['level'])
        elif isinstance(old,bool):
            if not isinstance(v,bool):raise ValueError(k+' must be boolean')
        elif k=='trigger_kinds':
            if not isinstance(v,list) or len(v)>len(ALLOWED_TRIGGER_KINDS) or any(not isinstance(x,str) or x not in ALLOWED_TRIGGER_KINDS for x in v):
                raise ValueError('invalid trigger kinds')
            # Reject duplicate list members; unknown event kinds must never trigger projection.
            if len(set(v))!=len(v):raise ValueError('duplicate trigger kind')
        elif isinstance(old,int):
            try:v=int(v)
            except (ValueError,TypeError):raise ValueError(k+' must be numeric')
            floor,ceil=({'duration_seconds':(2,60),'max_cards':(1,7),
                         'window_width':(320,4096),'window_height':(220,4096),
                         'display_scale':(60,400),'card_extra_height':(0,240),'card_body_lines':(1,7),'card_name_lines':(1,4),'name_font_size':(12,64),'meta_font_size':(12,48),'body_font_size':(12,64),
                         'idle_window_opacity':(0,100),'idle_background_opacity':(0,100),'idle_content_opacity':(0,100),
                         'active_window_opacity':(0,100),'active_background_opacity':(0,100),'active_content_opacity':(0,100),
                         'text_plate_opacity':(0,100),
                         'repeat_cooldown_seconds':(5,600),
                         'scroll_animation_ms':(120,2000),'scroll_gap_px':(0,30),
                         'duplicate_join_seconds':(0,10),'long_absence_days':(1,3650),
                         'frequent_window_days':(1,365),'frequent_min_sessions':(2,366),
                         'history_timeout_seconds':(2,15)}.get(k,(0,100)))
            if not floor<=v<=ceil:raise ValueError(k+' out of range')
        elif k.endswith('_color'):
            if not isinstance(v,str) or not re.fullmatch(r'#[0-9a-fA-F]{6}',v):raise ValueError('invalid text color')
            v=v.lower()
        elif k=='resize_mode':
            if v not in ('frame','proportional'):raise ValueError('invalid resize mode')
        elif k=='text_style':
            if v not in ('standard','bold','outline'):raise ValueError('invalid text style')
        elif k=='member_theme':
            if v not in ('studio','minimal','neon'):raise ValueError('invalid member display theme')
        elif k=='scroll_direction':
            if v not in ('up','down'):raise ValueError('invalid scroll direction')
        elif k=='language':
            if v not in ('zh','en','ja'):raise ValueError('unsupported language')
        elif k=='history_failure_mode':
            if v not in ('suppress','show_unavailable'):raise ValueError('invalid history failure mode')
        elif k=='level_logic':
            if v not in ('or','and'):raise ValueError('unsupported level rule')
        new[k]=v
    with LOCK:
        SETTINGS.parent.mkdir(parents=True,exist_ok=True)
        tmp=SETTINGS.with_suffix('.tmp')
        with tmp.open('w',encoding='utf-8') as f:
            json.dump(new,f,ensure_ascii=False,indent=2)
            f.flush();os.fsync(f.fileno())
        os.replace(tmp,SETTINGS)
    return new

def _string(v):
    if v is None:return ''
    return str(v)[:256]

def _int(v):
    try:return int(v) if v is not None and str(v).strip()!='' else None
    except (TypeError,ValueError,OverflowError):return None

def slim_event(record):
    """Return a small observation; never manufacture an entrance from a comment."""
    if not isinstance(record,dict):return None
    st=record.get('structured')
    if not isinstance(st,dict):st={}
    user=st.get('user')
    if not isinstance(user,dict):user=record.get('user') or {}
    if not isinstance(user,dict):user={}
    env=st.get('envelope') or st.get('treasure_box') or {}
    if not isinstance(env,dict):env={}
    uid=_string(user.get('user_id') or user.get('id') or env.get('sender_user_id'))
    if not uid:return None
    kind=_string(st.get('type') or record.get('kind') or 'unknown')
    return {'uid':uid,'handle':_string(user.get('unique_id') or user.get('display_id')) if user.get('user_id') or user.get('id') else '', 'avatar_url':_string(user.get('avatar_url') or user.get('avatar_thumb')),
            'nickname':member_unicode.truncate(user.get('nickname') or env.get('sender_name') or user.get('display_id') or user.get('unique_id') or '',256),
            'user_level':_int(user.get('user_level') if user.get('user_level') is not None else user.get('level')),
            'fan_level':_int(user.get('fan_club_level') if user.get('fan_club_level') is not None else user.get('fan_level')),
            'kind':kind,'time':_string(record.get('captured_at') or record.get('time')),
            'msg_id':_string(record.get('msg_id') or st.get('msg_id') or record.get('wire_common_msg_id') or ''),
            'room_id':_string(record.get('room_id')),'target':_string(record.get('target')),
            'collector_session_id':_string(record.get('collector_session_id'))}

def window_html():
    return (BASE/'member_window.html').read_text(encoding='utf-8')


def set_popup_opacity(port, opacity):
    """Best-effort Win32 transparency for ONLY this Collector's member popup.

    Layered-window global alpha affects Chrome window chrome AND its contents.
    Independent background/card alpha still belongs to CSS; browser page alpha
    alone must never be represented as native desktop transparency.
    """
    import sys
    if sys.platform != 'win32':
        return {'ok':False,'reason':'native_opacity_requires_windows'}
    try:
        port=int(port);opacity=int(opacity)
    except (ValueError, TypeError, OverflowError):
        raise ValueError('invalid popup port or opacity')
    if not 1<=port<=65535 or not 0<=opacity<=100:
        raise ValueError('invalid popup port or opacity')
    import ctypes
    from ctypes import wintypes
    user32=ctypes.WinDLL('user32',use_last_error=True)
    enum=ctypes.WINFUNCTYPE(wintypes.BOOL,wintypes.HWND,wintypes.LPARAM)
    user32.EnumWindows.argtypes=[enum,wintypes.LPARAM];user32.EnumWindows.restype=wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes=[wintypes.HWND];user32.GetWindowTextLengthW.restype=ctypes.c_int
    user32.GetWindowTextW.argtypes=[wintypes.HWND,wintypes.LPWSTR,ctypes.c_int];user32.GetWindowTextW.restype=ctypes.c_int
    user32.GetClassNameW.argtypes=[wintypes.HWND,wintypes.LPWSTR,ctypes.c_int];user32.GetClassNameW.restype=ctypes.c_int
    user32.IsWindowVisible.argtypes=[wintypes.HWND];user32.IsWindowVisible.restype=wintypes.BOOL
    getlong=getattr(user32,'GetWindowLongPtrW',None) or user32.GetWindowLongW
    setlong=getattr(user32,'SetWindowLongPtrW',None) or user32.SetWindowLongW
    getlong.argtypes=[wintypes.HWND,ctypes.c_int];getlong.restype=ctypes.c_ssize_t
    setlong.argtypes=[wintypes.HWND,ctypes.c_int,ctypes.c_ssize_t];setlong.restype=ctypes.c_ssize_t
    user32.SetLayeredWindowAttributes.argtypes=[wintypes.HWND,wintypes.COLORREF,wintypes.BYTE,wintypes.DWORD]
    user32.SetLayeredWindowAttributes.restype=wintypes.BOOL
    matching=[];prefix=f'TLC-MEMBER-{port}'
    def visit(hwnd,_):
        if not user32.IsWindowVisible(hwnd):return True
        n=user32.GetWindowTextLengthW(hwnd)
        if n< len(prefix) or n>300:return True
        title=ctypes.create_unicode_buffer(n+1);user32.GetWindowTextW(hwnd,title,n+1)
        if not title.value.startswith(prefix):return True
        cls=ctypes.create_unicode_buffer(128);user32.GetClassNameW(hwnd,cls,len(cls))
        if cls.value != 'Chrome_WidgetWin_1':return True
        matching.append(hwnd);return True
    cb=enum(visit);user32.EnumWindows(cb,0)
    successes=0;alpha=round(opacity*255/100)
    for hwnd in matching:
        style=getlong(hwnd,-20)
        if not style & 0x00080000:
            ctypes.set_last_error(0)
            setlong(hwnd,-20,style|0x00080000)
            if ctypes.get_last_error():continue
        if user32.SetLayeredWindowAttributes(hwnd,0,alpha,0x00000002):successes+=1
    return {'ok':successes>0,'matched':len(matching),'applied':successes,'opacity':opacity,
            'reason':None if successes else 'popup_not_found_or_windows_denied'}

# A native member overlay is an ordinary child of this Collector package.
# No second server, independent archive, external app installation, or persistent
# copy of historical viewer data is created by this bridge.
_NATIVE_LOCK = threading.Lock()
_NATIVE_FRAME = {'cards': [], 'preview': [], 'settings': {}, 'positioning': False, 'seq': 0}
_NATIVE_PROCESS = None
_NATIVE_READY_FILE = None
_NATIVE_LOG_FILE = None
_NATIVE_PORT = None
_NATIVE_STARTED_AT = 0.0


def native_frame():
    # Attach current ready local avatars without touching event timing, card
    # identity or the archive. This check is tiny (<=14 visible cards).
    with _NATIVE_LOCK:
        frame = dict(_NATIVE_FRAME)
        frame['cards'] = [dict(c) for c in _NATIVE_FRAME['cards']]
        frame['preview'] = [dict(c) for c in _NATIVE_FRAME['preview']]
    try:
        import avatar_profiles
        profiles = avatar_profiles.PROFILES.batch([c.get('uid') for c in frame['cards'] + frame['preview']])
        for c in frame['cards'] + frame['preview']:
            a = profiles.get(c.get('uid')) or {}
            if a.get('ready'):
                c['avatar_revision'] = a['version']
    except Exception:
        pass  # The overlay is still usable without a cache service.
    return frame


def publish_native_frame(data):
    """Keep only the most recent bounded UI snapshot, never historical facts."""
    if not isinstance(data, dict) or not isinstance(data.get('cards'), list):
        raise ValueError('invalid native frame')
    cards = data.get('cards', [])[:7]
    preview = data.get('preview', [])[:7] if isinstance(data.get('preview'), list) else []
    clean = []
    for entry in cards + preview:
        if not isinstance(entry, dict):
            raise ValueError('invalid card')
        clean.append({
            'id': str(entry.get('id', ''))[:96],
            'uid': str(entry.get('uid') or '')[:80],
            'name': member_unicode.truncate(entry.get('name', ''),100),
            'tags': [str(x)[:100] for x in (entry.get('tags') or [])[:4]],
            'lines': [str(x)[:550] for x in (entry.get('lines') or [])[:10]],
            'test': bool(entry.get('test', False)),
            'order': int(entry.get('order',0)),
        })
    permitted_settings = ('name_font_size','meta_font_size','body_font_size','name_color','meta_color','body_color','text_style','member_theme','language','active_background_opacity','active_content_opacity',
        'idle_background_opacity','idle_content_opacity','text_plate_opacity','display_scale','resize_mode','card_extra_height','card_body_lines','card_name_lines',
        'scroll_direction','scroll_animation_ms','scroll_gap_px',
        'window_width','window_height','remember_window_size')
    defaults = get_settings()
    raw = data.get('settings') if isinstance(data.get('settings'), dict) else {}
    settings = {k:raw.get(k, defaults[k]) for k in permitted_settings}
    # Verify scalar types and bounds; do not accept browser objects or arbitrary HTML.
    for k in permitted_settings:
        if isinstance(defaults[k], bool): settings[k] = bool(settings[k])
        elif isinstance(defaults[k], int):
            try: settings[k] = int(settings[k])
            except (TypeError, ValueError, OverflowError): settings[k] = defaults[k]
        else: settings[k] = str(settings[k])[:32]
    for key in ('active_background_opacity','active_content_opacity','idle_background_opacity','idle_content_opacity','text_plate_opacity'):
        settings[key] = max(0, min(100, settings[key]))
    settings['display_scale'] = max(60, min(400, settings['display_scale']))
    settings['card_extra_height']=max(0,min(240,settings['card_extra_height']))
    settings['card_body_lines']=max(1,min(7,settings['card_body_lines']))
    settings['card_name_lines']=max(1,min(4,settings['card_name_lines']))
    if settings['resize_mode'] not in ('frame','proportional'):settings['resize_mode']='frame'
    settings['scroll_animation_ms'] = max(120, min(2000, settings['scroll_animation_ms']))
    settings['scroll_gap_px'] = max(0, min(30, settings['scroll_gap_px']))
    settings['window_width'] = max(320, min(4096, settings['window_width']))
    settings['window_height'] = max(220, min(4096, settings['window_height']))
    with _NATIVE_LOCK:
        _NATIVE_FRAME.update({'cards': clean[:len(cards)], 'preview': clean[len(cards):],
                              'settings':settings, 'positioning':bool(data.get('positioning', False)), 'seq':_NATIVE_FRAME['seq']+1, 'emitted_at':__import__('time').time()})
        return {'ok': True, 'seq': _NATIVE_FRAME['seq']}


def _read_native_error():
    """Summarize the current child log; errors are never shown as success."""
    if _NATIVE_LOG_FILE is None:return '透明窗口启动失败，未生成诊断日志。'
    try:
        lines=Path(_NATIVE_LOG_FILE).read_text(encoding='utf-8',errors='replace').splitlines()
        for line in reversed(lines):
            line=line.strip()
            if line.startswith(('AttributeError:','OSError:','RuntimeError:','ValueError:','TypeError:','ImportError:')):
                return line[:350]
        if lines:return lines[-1][:350]
    except OSError:pass
    return '透明窗口启动失败，请打开程序目录 logs/member_native_startup_error.log 查看原因。'


def native_status():
    with _NATIVE_LOCK:
        proc=_NATIVE_PROCESS
        alive=proc is not None and proc.poll() is None
        ready=False
        if alive and _NATIVE_READY_FILE is not None:
            try:
                info=json.loads(Path(_NATIVE_READY_FILE).read_text(encoding='utf-8'))
                ready=info.get('pid')==proc.pid and info.get('port')==_NATIVE_PORT and info.get('drawn') is True
            except (OSError,ValueError,TypeError):pass
        state='ready' if ready else ('starting' if alive else 'stopped')
        error=None if alive else _read_native_error() if proc is not None else None
        return {'ok':True,'running':alive,'ready':ready,'state':state,
                'pid':proc.pid if proc is not None else None,
                'exit_code':proc.returncode if proc is not None and not alive else None,
                'elapsed_seconds':round(time.monotonic()-_NATIVE_STARTED_AT,2) if proc else None,
                'error':error}


def start_native_overlay(port, control_token=""):
    import subprocess
    global _NATIVE_PROCESS,_NATIVE_READY_FILE,_NATIVE_PORT,_NATIVE_STARTED_AT,_NATIVE_LOG_FILE
    if sys.platform != 'win32':return {'ok':False,'reason':'windows_only'}
    if not 1<=int(port)<=65535:raise ValueError('invalid port')
    try:
        from PIL import Image  # bundled in private portable Python
    except ImportError as exc:
        raise RuntimeError('透明投屏组件未安装完成，请重新运行 RUN_ME.cmd') from exc
    with _NATIVE_LOCK:
        if _NATIVE_PROCESS is not None and _NATIVE_PROCESS.poll() is None:
            return {'ok':True,'state':'ready' if _NATIVE_READY_FILE and Path(_NATIVE_READY_FILE).exists() else 'starting',
                    'pid':_NATIVE_PROCESS.pid}
        program=BASE/'member_native_overlay.py'
        if not program.is_file():raise FileNotFoundError('member_native_overlay.py missing')
        runtime_state=BASE/'_runtime_state'/'member_native'
        runtime_state.mkdir(parents=True,exist_ok=True)
        logfile=BASE/'logs'/f'member_native_process_{port}.log'
        logfile.parent.mkdir(parents=True,exist_ok=True)
        ready_file=runtime_state/f'{uuid.uuid4().hex}.json'
        _NATIVE_PORT=int(port)
        _NATIVE_READY_FILE=ready_file
        _NATIVE_LOG_FILE=logfile
        _NATIVE_STARTED_AT=time.monotonic()
        # pythonw has no terminal: always capture early startup errors inside
        # the extracted package, never in a user's global profile.
        with logfile.open('wb') as output:
            _NATIVE_PROCESS=subprocess.Popen([sys.executable,str(program),'--port',str(port),
                    '--ready-file',str(ready_file)],cwd=str(BASE),stdin=subprocess.DEVNULL,
                    stdout=output,stderr=subprocess.STDOUT,close_fds=True,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),
                    env=dict(os.environ,TLC_MEMBER_CONTROL_TOKEN=control_token))
        return {'ok':True,'state':'starting','pid':_NATIVE_PROCESS.pid}


def stop_native_overlay():
    global _NATIVE_PROCESS,_NATIVE_READY_FILE
    with _NATIVE_LOCK:
        proc = _NATIVE_PROCESS
        _NATIVE_PROCESS = None
        ready_file=_NATIVE_READY_FILE
        _NATIVE_READY_FILE=None
        _NATIVE_FRAME.update({'cards':[], 'preview':[], 'positioning':False, 'seq':_NATIVE_FRAME['seq']+1})
    if proc and proc.poll() is None:
        proc.terminate()
        try:proc.wait(timeout=2)
        except __import__('subprocess').TimeoutExpired:
            proc.kill();proc.wait(timeout=2)
    if ready_file is not None:
        try:Path(ready_file).unlink(missing_ok=True)
        except OSError:pass
    return {'ok': True}
