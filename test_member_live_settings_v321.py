"""Live presentation updates and bounded independent display journal."""
import tempfile,time,unittest,threading
from pathlib import Path
from unittest.mock import patch
import member_projection as mp
import member_native_runtime as rt
import member_alert_history as journal
import member_native_overlay as ov
from test_member_native_runtime_v3192 import FakeCollector,fixture,until

class LiveSettingsTests(unittest.TestCase):
    def setUp(self):
        rt.stop();self.tmp=tempfile.TemporaryDirectory();root=Path(self.tmp.name)
        self.patches=[patch.object(mp,'SETTINGS',root/'settings.json'),patch.object(journal,'PATH',root/'journal.sqlite3'),patch.object(rt,'_background_history',side_effect=fixture)]
        for p in self.patches:p.start()
        mp.save_settings({'concise_alerts':False})  # exercise detailed history rendering
        self.ctrl=FakeCollector();rt.start(self.ctrl)
    def tearDown(self):
        rt.stop()
        for p in reversed(self.patches):p.stop()
        self.tmp.cleanup()
    def save(self,**kw):mp.save_settings(kw);rt.settings_changed()
    def test_real_card_updates_without_event_or_lookup_and_keeps_expiry(self):
        self.ctrl.add();self.assertTrue(until(lambda:bool(mp.native_frame()['cards'])))
        before=mp.native_frame()['cards'][0];lookups=rt.status()['lookups'];expiry=rt._visible[0]['expires']
        self.save(language='en',show_first_event=False,show_previous_time=False,show_previous_stats=False,show_frequency=False,show_unknown_history=False,body_color='#ff8800',body_font_size=30,text_style='bold')
        self.assertTrue(until(lambda:mp.native_frame()['cards'][0]['lines']==[]))
        after=mp.native_frame();self.assertEqual(after['cards'][0]['id'],before['id']);self.assertEqual(after['settings']['body_color'],'#ff8800')
        self.assertEqual(rt.status()['lookups'],lookups);self.assertEqual(rt._visible[0]['expires'],expiry)
        self.save(show_previous_time=True)
        self.assertTrue(until(lambda:'Last seen' in str(mp.native_frame()['cards'][0]['lines'])))
    def test_held_preview_restyles_in_place_without_new_test(self):
        rt.preview({'force':True,'hold':True,'settings':{'language':'ja'}})
        self.assertTrue(until(lambda:bool(mp.native_frame()['preview'])))
        ident=mp.native_frame()['preview'][0]['id']
        self.save(language='zh',name_font_size=36,body_color='#ff3366',text_style='outline')
        self.assertTrue(until(lambda:mp.native_frame()['settings']['body_color']=='#ff3366'))
        frame=mp.native_frame();self.assertEqual(frame['preview'][0]['id'],ident);self.assertIn('以前来过',str(frame['preview'][0]['lines']))
        self.assertEqual(journal.read()['items'],[])
        self.assertEqual(rt._visible[0]['duration'],float('inf'))
    def test_history_merges_updates_survives_restart_and_reentry_gets_new_row(self):
        self.save(trigger_kinds=['join','gift'])
        self.ctrl.add();self.assertTrue(until(lambda:journal.read()['total']==1))
        row=journal.read()['items'][0];self.ctrl.add('gift','gift1')
        self.assertTrue(until(lambda:journal.read()['items'][0]['event_kind']=='gift'))
        updated=journal.read()['items'][0];self.assertEqual(updated['id'],row['id']);self.assertEqual(updated['first_at'],row['first_at']);self.assertGreater(updated['updated_at'],row['updated_at'])
        rt.stop();self.assertEqual(journal.read()['total'],1)
        rt.start(self.ctrl);self.ctrl.add(msg_id='new-entry')
        self.assertTrue(until(lambda:journal.read()['total']==2))
    def test_history_cap_and_special_names(self):
        cards=[dict(id=str(i),name='<script>👩🏽‍💻 é 🇯🇵</script>',uid=str(i),tags=[],lines=['مرحبا 日本語'],viewer_key=('room',str(i))) for i in range(1005)]
        journal.capture(cards);self.assertEqual(journal.read(1000)['total'],1000)
        self.assertEqual(journal.read()['items'][0]['name'],cards[0]['name'])
        journal.capture(cards);self.assertEqual(journal.read()['total'],1000)
    def test_atomic_patch_does_not_lose_geometry_or_color(self):
        barrier=threading.Barrier(2)
        def save(patch):barrier.wait();mp.save_settings(patch)
        threads=[threading.Thread(target=save,args=(p,)) for p in ({'window_width':900},{'body_color':'#12abef'})]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(mp.get_settings()['window_width'],900);self.assertEqual(mp.get_settings()['body_color'],'#12abef')
    def test_style_validation_and_actual_pixels(self):
        for v in ['red','#12','<script>']:
            with self.assertRaises(ValueError):mp.save_settings({'body_color':v})
        with self.assertRaises(ValueError):mp.save_settings({'body_font_size':0})
        card=dict(id='1',name='山田 👩🏽‍💻',tags=['Viewer level 40'],lines=['Hello 日本語 مرحبا'])
        a=ov.render_image(780,480,dict(cards=[card],settings=mp.DEFAULT))
        cfg=dict(mp.DEFAULT,body_font_size=32,name_color='#ff0000',meta_font_size=40,text_style='outline')
        b=ov.render_image(780,480,dict(cards=[card],settings=cfg))
        self.assertNotEqual(a.tobytes(),b.tobytes());self.assertEqual(b.getpixel((0,0))[3],0)
        layout=ov._layout(780,480,[card],cfg)[0][0][1]
        self.assertGreater(layout['badge_width'],66);self.assertEqual(layout['linefont'].size,32)

if __name__=='__main__':unittest.main()
