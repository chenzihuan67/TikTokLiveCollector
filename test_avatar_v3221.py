"""v3.22.1 avatar and large native-viewport regressions; completely offline.

These tests must not alter any real account, session.db, archived history, or OBS.
"""
import ast
import tempfile
import time
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw

import avatar_profiles
import history_ui
import member_projection
import member_native_overlay
import member_native_runtime

ROOT=Path(__file__).parent

def source_function(file, name, cls=None, extra=None):
    """Test pure shipping functions without importing Windows/TikTok SDK."""
    tree=ast.parse((ROOT/file).read_text(encoding='utf-8-sig'))
    scope=tree.body
    if cls:
        scope=next(x.body for x in tree.body if isinstance(x,ast.ClassDef) and x.name==cls)
    func=next(x for x in scope if isinstance(x, (ast.FunctionDef,ast.AsyncFunctionDef)) and x.name==name)
    func.decorator_list=[]
    code=compile(ast.Module(body=[func],type_ignores=[]),str(ROOT/file),'exec')
    symbols=dict(extra or {})
    exec(code,symbols)
    return symbols[name]

def safe_get(obj,*keys,default=None):
    for key in keys:
        value=obj.get(key) if isinstance(obj,dict) else getattr(obj,key,None)
        if value is not None:return value
    return default

all_image_urls=source_function('collector.py','all_image_urls')
user_info=source_function('collector.py','user_info',extra={
    'safe_get':safe_get, 'infer_levels':lambda user:(None,None,None,[]),
    'all_image_urls':all_image_urls})
compact_user_profile=source_function('collector.py','_compact_user_profile',cls='Collector')
expand_user_profile=source_function('gui.py','_expand_user_profile',cls='CollectorController')

GOOD='https://p16-sign.tiktokcdn-us.com/tos-avatar/test?x=1'
GOOD2='https://p16-sign.tiktokcdn-us.com/tos-avatar/new?x=2'


def img_png(color=(10,100,210)):
    buf=BytesIO()
    Image.new('RGB',(40,40),color).save(buf,format='PNG')
    return buf.getvalue()


class AvatarSourceTests(unittest.TestCase):
    def test_all_ordinary_user_events_can_expose_thumb(self):
        info=user_info({'id':123456,'nickname':'长昵称 𠮷','avatar_thumb':{'url_list':[GOOD]}})
        self.assertEqual(info['user_id'],'123456')
        self.assertEqual(info['avatar_url'],GOOD)

    def test_python_sdk_user_object_avatar(self):
        user=SimpleNamespace(id=42,nickname='X',avatar_thumb=SimpleNamespace(url_list=[GOOD]))
        self.assertEqual(user_info(user)['avatar_url'],GOOD)

    def test_string_url_also_accepted(self):
        self.assertEqual(user_info({'id':'7','avatar_url':GOOD})['avatar_url'],GOOD)

    def test_absent_field_never_invents_avatar(self):
        self.assertIsNone(user_info({'id':'7','nickname':'X'})['avatar_url'])

    def test_compressed_user_profile_carries_avatar(self):
        p=compact_user_profile({'user_id':'123','nickname':'X','avatar_url':GOOD})
        self.assertEqual(p['av'],GOOD)
        self.assertEqual(expand_user_profile('123',p)['avatar_url'],GOOD)

    def test_member_event_projection_uid_and_avatar(self):
        slim=member_projection.slim_event({'structured':{'user':{'user_id':'123','nickname':'X','avatar_url':GOOD}},'kind':'join'})
        self.assertEqual(slim['uid'],'123')
        self.assertEqual(slim['avatar_url'],GOOD)


class AvatarSecurityTests(unittest.TestCase):
    def test_url_allowlist_and_ssrf_protection(self):
        for bad in ('http://p16.tiktokcdn.com/a','file:///etc/passwd',
                    'https://localhost/a','https://127.0.0.1/a',
                    'https://tiktokcdn.com.evil.invalid/a',
                    'https://user@tiktokcdn.com/a','https://tiktokcdn.com:8443/a',
                    'https://example.com/a', 'https://tiktokcdn.com@127.0.0.1/a'):
            self.assertFalse(avatar_profiles.valid_url(bad),bad)
        self.assertTrue(avatar_profiles.valid_url(GOOD))

    def test_invalid_uid_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p=avatar_profiles.AvatarProfiles(Path(d)/'a.db',Path(d)/'images',start_threads=False)
            for uid in ('../7','a12','UID123','', '1'*100):
                self.assertFalse(p.observe(uid,GOOD))
            self.assertEqual(p.get('../7'),{'ready':False,'version':0})

    def test_only_latest_url_persists_and_missing_never_erases(self):
        with tempfile.TemporaryDirectory() as d:
            db,root=Path(d)/'a.db',Path(d)/'images'
            p=avatar_profiles.AvatarProfiles(db,root,start_threads=False)
            self.assertTrue(p.observe('133',GOOD))
            self.assertFalse(p.observe('133',None))
            self.assertFalse(p.observe('133',GOOD))
            self.assertTrue(p.observe('133',GOOD2))
            self.assertEqual(len(p._rows),1)
            self.assertEqual(p._rows['133'].revision,2)
            self.assertEqual(p.flush(),1)
            p2=avatar_profiles.AvatarProfiles(db,root,start_threads=False)
            p2.get('133',schedule=False)
            self.assertEqual(p2._rows['133'].url,GOOD2)
            self.assertEqual(len(p2._rows),1)

    def test_not_ready_has_stable_placeholder_and_no_fetch(self):
        calls=[]
        with tempfile.TemporaryDirectory() as d:
            p=avatar_profiles.AvatarProfiles(Path(d)/'a.db',Path(d)/'images',start_threads=False,
                                             fetch=lambda _:calls.append(_))
            p.observe('123',GOOD)
            self.assertFalse(p.get('123')['ready'])
            self.assertEqual(calls,[])  # scheduled, not downloaded synchronously

    def test_image_processing_stays_tiny(self):
        result=avatar_profiles.AvatarProfiles._png_bytes(img_png())
        with Image.open(BytesIO(result)) as img:
            self.assertEqual(img.size,(40,40))

    def test_background_image_async_and_stale_download_must_not_revert(self):
        fetch_count=[]
        def fetch(url):
            fetch_count.append(url)
            if url==GOOD:
                time.sleep(.12)
                return img_png((100,0,0))
            return img_png((0,200,0))
        with tempfile.TemporaryDirectory() as d:
            p=avatar_profiles.AvatarProfiles(Path(d)/'a.db',Path(d)/'images',fetch=fetch)
            self.assertTrue(p.observe('1234',GOOD))
            p.get('1234')
            # Wait for the older request to actually be in flight.
            deadline=time.monotonic()+2
            while GOOD not in fetch_count and time.monotonic()<deadline:time.sleep(.01)
            self.assertIn(GOOD,fetch_count)
            self.assertTrue(p.observe('1234',GOOD2))
            # Do not treat a stale finish as a ready image for the newer URL.
            time.sleep(.25)
            self.assertFalse(p.get('1234',schedule=False)['ready'])
            deadline=time.monotonic()+4
            while time.monotonic()<deadline:
                info=p.get('1234')
                if info['ready']:break
                time.sleep(.04)
            self.assertTrue(info['ready'])
            self.assertEqual(info['version'],2)
            with Image.open(info['path']) as im:
                self.assertEqual(im.getpixel((15,15))[:3],(0,200,0))
            p.flush()


class NativeViewportAvatarTests(unittest.TestCase):
    def test_viewport_accepts_beyond_former_1920_ceiling(self):
        old=member_native_runtime._viewport
        try:
            self.assertTrue(member_native_runtime.set_viewport(2500,2200)['ok'])
            self.assertEqual(member_native_runtime._viewport,(2500,2200))
            for w,h in ((4097,200),(640,4097)):
                with self.assertRaises(ValueError):member_native_runtime.set_viewport(w,h)
        finally:
            member_native_runtime._viewport=old

    def test_proportional_corner_expands_past_old_max_and_keeps_ratio(self):
        r,ratio=member_native_overlay.projected_resize_rect((5,5,3005,1905),8,780,480)
        self.assertGreater(r[2]-r[0],2560)
        self.assertGreater(r[3]-r[1],1500)
        self.assertLess(abs((r[2]-r[0])/780-(r[3]-r[1])/480),.005)

    def test_render_portrait_beyond_old_1920_height(self):
        im=member_native_overlay.render_image(900,2080,{'cards':[{'uid':'123','name':'来客测试','tags':['Lv 35'],'lines':['上次来访 2026/11/21 20:00']}], 'settings':{'display_scale':100,'language':'zh'}})
        self.assertEqual(im.size,(900,2080))
        self.assertTrue(im.getbbox())

    def test_name_layout_does_not_shift_when_avatar_becomes_ready(self):
        c={'uid':'123','name':'超长用户名なんとか𠮷🌸','tags':['Lv35'], 'lines':['上次来访'], 'avatar_revision':0}
        d=ImageDraw.Draw(Image.new('RGBA',(1,1)))
        a=member_native_overlay.card_metrics(d,c,700,1.0,'ja')
        c['avatar_revision']=1
        b=member_native_overlay.card_metrics(d,c,700,1.0,'ja')
        self.assertEqual(a['height'],b['height'])
        self.assertEqual(a['name'],b['name'])
        self.assertEqual(a['avatar_size'],b['avatar_size'])

    def test_native_frame_attaches_only_local_revision(self):
        card={'id':'a','uid':'123','name':'X','avatar_url':GOOD,'tags':[],'lines':[]}
        with patch.object(avatar_profiles.PROFILES, 'batch', lambda u:{'123':{'ready':True,'version':5}}):
            member_projection.publish_native_frame({'cards':[card], 'settings':{'display_scale':400,'window_width':3000,'window_height':2200}})
            frame=member_projection.native_frame()
        self.assertEqual(frame['cards'][0]['uid'],'123')
        self.assertEqual(frame['cards'][0]['avatar_revision'],5)
        self.assertEqual(frame['settings']['display_scale'],400)
        self.assertEqual(frame['settings']['window_width'],3000)
        self.assertEqual(frame['settings']['window_height'],2200)

    def test_history_and_user_360_use_same_avatar_component(self):
        self.assertIn('avatar_ui.js',history_ui.render('tok'))
        self.assertIn('userAction(r.nickname,r.user_id',history_ui.render('tok'))
        self.assertIn('data-avatar-uid',(ROOT/'audience_ui.py').read_text())
        self.assertIn('/api/avatars',(ROOT/'avatar_ui.js').read_text())


if __name__=='__main__':
    unittest.main()
