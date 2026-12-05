"""Position guide is manual-only, non-archiving, and fully invisible when off."""
import collections
import threading
import time
import unittest
from pathlib import Path
from PIL import Image
import member_native_overlay as overlay
import member_native_runtime as rt
import member_projection as bridge


class FakeCollector:
    def __init__(self):
        self.lock=threading.RLock()
        self.member_epoch=1
        self.member_serial=0
        self.member_feed=collections.deque(maxlen=100)
        self.session_dir='fixture'
    def update_gui_cache(self):pass


def until(predicate, duration=3):
    deadline=time.monotonic()+duration
    while time.monotonic()<deadline:
        if predicate():return True
        time.sleep(.05)
    return False


class PositioningTests(unittest.TestCase):
    def test_empty_mode_invisible_and_guide_visible(self):
        source={'cards':[], 'settings':{'language':'zh','active_background_opacity':0, 'active_content_opacity':100}}
        normal=overlay.render_image(420,270,source)
        self.assertIsNone(normal.getbbox())
        guide=overlay.render_image(420,270,{**source,'positioning':True})
        self.assertEqual(guide.size,(420,270))
        self.assertGreater(guide.getpixel((0,0))[3],150)
        self.assertEqual(guide.getpixel((200,150))[3],0) # content area must stay clear when positioning
        self.assertGreater(guide.getpixel((100,32))[3],200)
        self.assertIsNone(overlay.render_image(420,270,{**source,'positioning':False}).getbbox())

    def test_runtime_toggles_without_alert_or_database(self):
        rt.stop()
        controller=FakeCollector()
        rt.start(controller)
        try:
            self.assertTrue(until(lambda:bridge.native_frame().get('emitted_at')))
            self.assertFalse(rt.status()['positioning'])
            baseline=rt.status()['shown']
            self.assertEqual(rt.set_positioning(True),{'ok':True,'positioning':True})
            self.assertTrue(until(lambda:bridge.native_frame().get('positioning') is True))
            self.assertFalse(bridge.native_frame()['cards'])
            self.assertFalse(bridge.native_frame()['preview'])
            self.assertEqual(rt.status()['shown'],baseline)
            self.assertEqual(rt.status()['events'],0)
            self.assertEqual(rt.set_positioning(False),{'ok':True,'positioning':False})
            self.assertTrue(until(lambda:bridge.native_frame().get('positioning') is False))
        finally:rt.stop()
        self.assertFalse(rt.status()['positioning'])
        self.assertFalse(bridge.native_frame()['positioning'])

    def test_guide_does_not_hide_real_cards(self):
        sample={'cards':[{'id':'1','name':'VIP','tags':['Lv40'],'lines':['Back after 10 days']}],
                'settings':{'language':'en','active_background_opacity':0,'active_content_opacity':100},
                'positioning':True}
        image=overlay.render_image(480,320,sample)
        self.assertGreater(image.getpixel((0,0))[3],120)
        self.assertGreater(max(image.getchannel('A').getextrema()),240)

    def test_gui_wiring_and_user_phrasing(self):
        gui=Path(__file__).with_name('gui.py').read_text(encoding='utf8')
        self.assertIn('onclick="toggleMemberPositioning(true)"',gui)
        self.assertIn('onclick="toggleMemberPositioning(false)"',gui)
        self.assertIn("p == '/api/member/native/positioning'",gui)
        self.assertIn('没有观众提醒时',gui)
        self.assertIn('async function toggleMemberPositioning(show)',gui)

    def test_reject_unknown_mode_or_unstarted_runtime(self):
        rt.stop()
        self.assertFalse(rt.set_positioning(True)['ok'])
        with self.assertRaises(ValueError):rt.set_positioning('yes')

if __name__=='__main__':unittest.main()
