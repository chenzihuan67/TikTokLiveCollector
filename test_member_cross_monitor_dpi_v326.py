"""Cross-monitor geometry policy regression. Win32 real hardware still unverified."""
import unittest
from pathlib import Path
from PIL import Image,ImageDraw
from member_native_overlay import dpi_preserved_rect,completed_gesture_geometry,projected_resize_rect,card_metrics

HERE=Path(__file__).resolve().parent

class CrossMonitorDpiTests(unittest.TestCase):
    def test_move_from_100_to_150_dpi_keeps_actual_pixel_dimensions(self):
        old=(780,480)
        # Typical WM_DPICHANGED suggestion: width/height multiplied by 1.5
        suggestion=(200,-1400,200+1170,-1400+720)
        fixed=dpi_preserved_rect(suggestion,old)
        self.assertEqual(fixed,(200,-1400,980,-920))
        self.assertEqual(completed_gesture_geometry(old,fixed,False),{
            'width':780,'height':480,'x':200,'y':-1400})

    def test_move_back_does_not_accumulate_scaling(self):
        expected=(780,480)
        x,y=0,0
        for n in range(40):
            factor=(1.5 if n%2==0 else 2/3)
            suggested=(x+24,y+12,x+24+round(expected[0]*factor),y+12+round(expected[1]*factor))
            new=dpi_preserved_rect(suggested,expected)
            geometry=completed_gesture_geometry(expected,new,False)
            x,y=geometry['x'],geometry['y']
            self.assertEqual((geometry['width'],geometry['height']),expected)

    def test_actual_resize_changes_only_dimensions_and_may_change_scale(self):
        old=(780,480)
        resized,_=projected_resize_rect((100,300,1100,920),8,*old)
        geometry=completed_gesture_geometry(old,resized,True)
        self.assertNotEqual((geometry['width'],geometry['height']),old)
        self.assertNotIn('display_scale',geometry)
        self.assertEqual(geometry['x'],resized[0])
        self.assertEqual(geometry['y'],resized[1])

    def test_plain_move_not_saved_as_resize_even_if_win32_changed_size(self):
        old=(720,480)
        after=(210,360,1110,960)  # Window temporarily grew during DPI transition
        data=completed_gesture_geometry(old,after,False)
        self.assertEqual((data['width'],data['height']),old)
        self.assertEqual((data['x'],data['y']),(210,360))

    def test_same_text_metrics_when_moving_without_manual_resize(self):
        card={'name':'Sakura 桜 ✨','tags':['Lv40'],'lines':['来过十次','上次记录昨日']}
        drawing=ImageDraw.Draw(Image.new('RGBA',(1,1)))
        cfg={'name_font_size':34,'meta_font_size':24,'body_font_size':20,'display_scale':100}
        old=card_metrics(drawing,card,720,1,'ja',cfg=cfg)
        new=card_metrics(drawing,card,dpi_preserved_rect((100,100,1270,820),(780,480))[2]-100-28,1,'ja',cfg=cfg)
        self.assertEqual(old['height'],new['height'])
        self.assertEqual(old['titlefont'].size,new['titlefont'].size)
        self.assertEqual(old['linefont'].size,new['linefont'].size)

    def test_wm_handlers_present_and_only_user_resize_syncs_size(self):
        script=(HERE/'member_native_overlay.py').read_text(encoding='utf-8')
        self.assertIn('WM_GETDPISCALEDSIZE=0x02E4',script)
        self.assertIn('if msg==WM_DPICHANGED:',script)
        self.assertIn('dpi_preserved_rect(',script)
        self.assertIn('geometry_updates.submit(saved_geometry[0],resized,cfg_remember[0])',script)
        self.assertIn('if not resized and (wdt,hgt)!=initial_size:',script)

if __name__=='__main__':unittest.main()
