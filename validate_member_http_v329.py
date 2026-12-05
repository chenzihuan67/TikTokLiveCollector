"""Actual localhost Handler/runtime/render integration; Windows collector/start stubbed."""
import sys,types,json,tempfile,threading,time,urllib.request,urllib.error
from pathlib import Path
from unittest.mock import patch
from http.server import ThreadingHTTPServer
import member_alert_history as journal
import member_projection as mp
import member_native_runtime as rt
from member_native_overlay import render_image
from test_member_native_runtime_v3192 import FakeCollector,fixture

def main():
    with tempfile.TemporaryDirectory() as td:
        stub=types.ModuleType('collector');stub.VERSION='3.20.9';stub.DATA=Path(td)/'data';sys.modules['collector']=stub
        import gui
        ctrl=FakeCollector();checks=[]
        def opened(port,token=''):
            assert token==gui.CONTROL_TOKEN
            return {'ok':True,'state':'starting'}
        with patch.object(journal,'PATH',Path(td)/'journal.sqlite3'),patch.object(gui,'CTRL',ctrl),patch.object(mp,'SETTINGS',Path(td)/'member.json'),patch.object(mp,'start_native_overlay',opened),patch.object(rt,'_background_history',side_effect=fixture):
            server=ThreadingHTTPServer(('127.0.0.1',0),gui.Handler)
            threading.Thread(target=server.serve_forever,daemon=True).start()
            base=f'http://127.0.0.1:{server.server_port}'
            def call(path,payload=None,auth=True):
                headers={'Content-Type':'application/json'}
                if auth:headers['X-TLC-Control-Token']=gui.CONTROL_TOKEN
                req=urllib.request.Request(base+path,data=json.dumps(payload).encode() if payload is not None else None,headers=headers)
                with urllib.request.urlopen(req,timeout=3) as res:return json.load(res)
            try:
                try:call('/api/member/native/viewport',{'width':420,'height':270},False);raise AssertionError('auth missing')
                except urllib.error.HTTPError as e:assert e.code==403
                call('/api/member/native/open',{});assert rt.status()['running']
                call('/api/member/settings',{'language':'ja','member_theme':'neon','active_background_opacity':94})
                call('/api/member/native/viewport',{'width':420,'height':270});assert rt.status()['viewport']==(420,270)
                checks+=['unauthenticated resize rejected','open token forwarded','authenticated actual viewport updated']
                call('/api/member/native/preview',{'force':True,'mode':'repeat_sequence','level':40,'nickname':'🍓👩🏽‍💻山田 é 🇯🇵'})
                seen=set();frames=0
                for i in range(30):
                    time.sleep(.16)
                    f=call('/api/member/native/frame');assert len(f['preview'])<=1
                    if f['preview']:
                        seen.add(f['preview'][0]['id']);frames+=1
                        im=render_image(420,270,f);assert im.getbbox() and im.getpixel((0,0))[3]==0
                assert len(seen)==1 and frames>15
                assert call('/api/member/native/frame')['settings']['member_theme']=='neon'
                checks+=['timed multi-event same user stable ID','HTTP snapshot rendered with production Pillow','theme transmitted']
                call('/api/member/settings',{'body_color':'#ff9933','name_font_size':30,'text_style':'outline','show_first_event':False})
                time.sleep(.5)
                f=call('/api/member/native/frame');assert f['settings']['body_color']=='#ff9933'
                assert all('回目の入室' not in str(c['lines']) for c in f['preview'])
                assert call('/api/member/alert-history')['total']==0
                checks+=['HTTP save updates running preview without retrigger','test previews excluded from journal']
                call('/api/member/native/preview-clear',{})
                call('/api/member/native/positioning',{'enabled':True});time.sleep(.25)
                f=call('/api/member/native/frame');assert f['positioning'] and not f['preview']
                assert render_image(420,270,f).getpixel((0,0))[3]>0
                checks+=['clear preserves idle positioning frame']
                call('/api/member/settings',{'window_width':617,'window_height':1920,'display_scale':113})
                geometry=call('/api/member/native/status')['geometry']
                assert geometry=={'window_width':617,'window_height':1920,'display_scale':113}
                call('/api/member/native/viewport',{'width':617,'height':1920})
                checks+=['portrait viewport accepted; saved geometry returned to operator page']
                ctrl.add();time.sleep(.7)
                assert call('/api/member/native/frame')['cards']
                first=call('/api/member/alert-history');assert first['total']==1
                ctrl.add('gift','gift-B');time.sleep(.5)
                second=call('/api/member/alert-history');assert second['total']==1 and second['items'][0]['event_kind']=='join'
                assert first['items'][0]['id']==second['items'][0]['id']
                checks+=['real display journal readable over HTTP','unchecked gift preserves join in journal']
                call('/api/member/settings',{'concise_alerts':True,'show_frequency':True,'show_interaction_sessions':True,'show_last_comment':True})
                sample=call('/api/member/content-example')
                assert any('直近30日' in line for line in sample['lines'])
                assert any('でギフト' in line for line in sample['lines'])
                assert any('また来ます' in line for line in sample['lines'])
                assert call('/api/member/alert-history')['total']==1
                call('/api/member/settings',{'show_frequency':False})
                assert not any('通算' in line for line in call('/api/member/content-example')['lines'])
                checks+=['operator sample uses saved content options without creating alerts']
                # Pin a long-name test as a real join remains visible.
                call('/api/member/native/preview',{'force':True,'hold':True,'replace_test_cards':True,'level':40,'nickname':'春風「Alex」🍓 👩🏽‍💻 🇯🇵'})
                time.sleep(.9)
                f=call('/api/member/native/frame')
                assert len(f['preview'])==1 and f['cards']
                call('/api/member/native/preview',{'force':True,'replace_test_cards':True,'mode':'scroll_sequence'})
                time.sleep(1.8)
                f=call('/api/member/native/frame')
                assert f['preview'] and all(c['name']!='春風「Alex」🍓 👩🏽‍💻 🇯🇵' for c in f['preview'])
                assert call('/api/member/alert-history')['total']==1
                checks+=['held native sample replaced by multi-viewer sequence without extra journal entries']
                call('/api/member/native/close',{});assert not rt.status()['running']
                checks+=['fake Collector feed to history to native HTTP snapshot','stop clears runtime']
            finally:rt.stop();server.shutdown();server.server_close()
        out=Path(__file__).parent/'docs'/'validation_v3.20.9'/'http_live_settings.json'
        result=dict(platform='Linux actual localhost HTTP and Pillow; Windows child and live source stubbed',checks=checks,rendered_frames=frames)
        out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(json.dumps(result,ensure_ascii=False,indent=2));print(json.dumps(result,ensure_ascii=False))
if __name__=='__main__':main()
