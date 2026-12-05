"""Native transparent overlay regression: real alpha, bounded local frame, no archive writes."""
from __future__ import annotations
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from PIL import Image
import member_projection as mp
import member_native_overlay as native

class MemberNativeTests(unittest.TestCase):
    def test_truly_transparent_background_independent_of_text(self):
        card={'id':'c1','name':'Yusho VIP','tags':['Lv35'],
              'lines':['Back after 15 days','Previously seen in 10 streams']}
        data={'cards':[card], 'settings':{
            'language':'en','active_background_opacity':0,
            'active_content_opacity':100,'display_scale':100}}
        im=native.render_image(640,370,data)
        self.assertEqual(im.mode,'RGBA')
        self.assertEqual(im.getpixel((610,10))[3],0, 'fully transparent empty corner')
        alphas=[a for *_,a in im.getdata()]
        self.assertGreater(max(alphas),230,'opaque text must remain visible')
        self.assertEqual(im.getpixel((400,150))[3],0,'empty interior must reveal desktop')
        dark={**data,'settings':{**data['settings'],'active_background_opacity':90}}
        im2=native.render_image(640,370,dark)
        self.assertGreater(sum(a>70 for *_,a in im2.getdata()),sum(a>70 for *_,a in im.getdata())+5000)

    def test_empty_window_is_completely_transparent(self):
        im=native.render_image(420,270,{'cards':[],'settings':{'active_background_opacity':100}})
        self.assertIsNone(im.getbbox())

    def test_native_bridge_does_not_archive_or_write_configs(self):
        with TemporaryDirectory() as td,patch.object(mp,'SETTINGS',Path(td)/'config.json'):
            r=mp.publish_native_frame({'cards':[{'id':'1','name':'Alice','tags':['Lv40'],'lines':['Last seen 5 days ago']}],
                'preview':[{'id':'test','name':'TEST','test':True}],
                'settings':{'active_background_opacity':0,'active_content_opacity':100}})
            self.assertTrue(r['ok'])
            f=mp.native_frame()
            self.assertEqual(f['cards'][0]['name'],'Alice')
            self.assertEqual(f['preview'][0]['test'],True)
            self.assertEqual(f['settings']['active_background_opacity'],0)
            self.assertFalse(list(Path(td).iterdir()),'query and simulation may not persist viewer history')

    def test_native_overlay_integrated_into_main_gui_not_second_installer(self):
        gui=Path(__file__).with_name('gui.py').read_text(encoding='utf8')
        html=Path(__file__).with_name('member_window.html').read_text(encoding='utf8')
        self.assertIn('/api/member/native/open',gui)
        self.assertIn('/api/member/native/frame',gui)
        self.assertIn('member_native_runtime.start(CTRL)',gui)
        self.assertNotIn('native_engine=1',gui)
        self.assertIn('function publishNativeFrame()',html)
        self.assertIn('IS_NATIVE_ENGINE',html)
        self.assertNotIn("window.open('/member/window'",gui)
        self.assertIn('Pillow==11.3.0',Path(__file__).with_name('BUILD_ONCE.ps1').read_text(encoding='utf-8-sig'))

    def test_native_api_not_available_outside_windows(self):
        if sys.platform!='win32':
            self.assertEqual(mp.start_native_overlay(53122)['reason'],'windows_only')

if __name__=='__main__':unittest.main()
