"""Version-local display preferences, shared by all pages and dialogs."""
import json,os,secrets,sys,threading
from pathlib import Path
BASE=Path(sys.executable).resolve().parent if getattr(sys,'frozen',False) else Path(__file__).resolve().parent
TOKEN=secrets.token_hex(24)
LOCK=threading.Lock()
PATH=BASE/'config'/'display.json'

def read_timezone():
    from zoneinfo import ZoneInfo
    try:
        zone=json.loads(PATH.read_text(encoding='utf-8')).get('timezone','Asia/Tokyo')
        return ZoneInfo(zone).key
    except Exception:return 'Asia/Tokyo'

def write_preferences(**changes):
    with LOCK:
        try: data=json.loads(PATH.read_text(encoding='utf-8'))
        except (OSError,ValueError):data={}
        if not isinstance(data,dict):data={}
        data.update(changes);PATH.parent.mkdir(parents=True,exist_ok=True)
        tmp=PATH.with_suffix('.tmp');tmp.write_text(json.dumps(data),encoding='utf-8');os.replace(tmp,PATH)

def set_timezone(zone):
    from zoneinfo import ZoneInfo
    zone=ZoneInfo(zone).key;write_preferences(timezone=zone);return zone

def read():
    try:
        value=int(json.loads(PATH.read_text(encoding='utf-8'))['scale'])
        return max(70,min(175,value))
    except Exception:return 100

def get(handler,path):
    if path!='/api/display':return False
    handler.send_json({'scale':read(),'timezone':read_timezone()});return True

def post(handler,path):
    if path!='/api/display':return False
    if handler.headers.get('X-Display-Token')!=TOKEN:
        handler.send_json({'error':'请刷新页面后重试'},403);return True
    try:
        scale=max(70,min(175,int(handler.body_json().get('scale',100))))
        write_preferences(scale=scale)
        handler.send_json({'scale':scale})
    except Exception as e:handler.send_json({'error':str(e)},400)
    return True

SCRIPT=r'''<style>
body{font-family:"Segoe UI","Yu Gothic UI","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}button,input,select,textarea{font-family:inherit}button:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:2px solid #9bc9ff;outline-offset:-2px}tbody tr:hover{background-color:rgba(139,183,221,.06)}h1{letter-spacing:-.025em}dialog::backdrop{background:#05090db8}
#tlcScale{position:fixed;right:12px;bottom:10px;z-index:2147483647;background:#192128;color:#edf5f7;border:1px solid #6a8090;border-radius:8px;padding:5px 9px;font:12px sans-serif}#tlcScale select{background:#192128;color:#edf5f7;font:inherit;border:0;padding:3px}dialog{max-width:calc(95vw / var(--tlc-scale,1));max-height:calc(90vh / var(--tlc-scale,1));overflow:auto}.app{height:calc(100vh / var(--tlc-scale,1))!important}.modal{max-height:calc(90vh / var(--tlc-scale,1));overflow:auto}
</style><script>(()=>{const box=document.createElement('label');box.id='tlcScale';box.textContent='内容大小 ';const select=document.createElement('select');select.setAttribute('aria-label','内容大小');for(const n of [70,85,100,115,130,150,175])select.add(new Option(n===100?'100% 默认':n+'%',n));box.append(select);document.body.append(box);let channel=null;try{channel=new BroadcastChannel('tlc-display-'+location.port)}catch(e){}function apply(n){n=Math.max(70,Math.min(175,Number(n)||100));document.documentElement.style.zoom=n/100;document.documentElement.style.setProperty('--tlc-scale',n/100);select.value=String(n)}async function refresh(){try{const r=await fetch('/api/display');apply((await r.json()).scale)}catch(e){}}if(channel)channel.onmessage=e=>apply(e.data);select.onchange=async()=>{const n=Number(select.value);apply(n);if(channel)channel.postMessage(n);try{const r=await fetch('/api/display',{method:'POST',headers:{'Content-Type':'application/json','X-Display-Token':'__DISPLAY_TOKEN__'},body:JSON.stringify({scale:n})});if(!r.ok)throw Error('保存失败')}catch(e){box.title='本次缩放已生效，但设置保存失败'}};document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh()});window.addEventListener('pagehide',()=>{if(channel)channel.close()});refresh()})();</script>'''

def decorate(html):
    return html.replace('</body>',SCRIPT.replace('__DISPLAY_TOKEN__',TOKEN)+'</body>') if '</body>' in html else html.replace('</html>',SCRIPT.replace('__DISPLAY_TOKEN__',TOKEN)+'</html>')
