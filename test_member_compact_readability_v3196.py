"""Regression for field-reported giant empty overlay frame and unreadable text."""
import unittest
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory
from PIL import Image, ImageDraw
import member_projection as config
import member_native_overlay as native

CARD={'id':'real-1','name':'小満🍓Lv40', 'tags':['用户等级40','好久没来了！'],
      'lines':['这场直播第1次进来 · 2026/11/17 21:50',
               '上次记录到他：2026/10/08 21:50',
               '上次那场：评论8条，礼物2次，宝箱1条。']}

class CompactReadableTests(unittest.TestCase):
    def config(self,**kwargs):
        return dict({'language':'zh','active_background_opacity':0,
                     'active_content_opacity':100,'text_plate_opacity':82,
                     'scroll_direction':'up','display_scale':100},**kwargs)

    def test_one_card_is_at_top_not_bottom(self):
        for positioning,top in [(False,12),(True,42)]:
            state={'cards':[CARD], 'settings':self.config(), 'positioning':positioning}
            y=native._layout(780,480,[CARD],dict(state['settings'],_positioning=positioning))[0][0][2]
            self.assertEqual(y,top)
            im=native.render_image(780,480,state)
            self.assertEqual(im.getpixel((500,290))[3],0, 'no unrequested window-wide tint')

    def test_backing_is_limited_to_actual_text(self):
        base={'cards':[CARD],'settings':self.config(text_plate_opacity=0)}
        with_plate={'cards':[CARD],'settings':self.config()}
        a=native.render_image(780,480,base)
        b=native.render_image(780,480,with_plate)
        self.assertEqual(b.getpixel((500,300))[3],0)
        self.assertGreater(sum(aa>20 for aa in b.getchannel('A').getdata()),
                           sum(aa>20 for aa in a.getchannel('A').getdata())+1500)
        self.assertLess(sum(aa>20 for aa in b.getchannel('A').getdata()),60000)

    def test_text_size_and_no_crowding(self):
        metric=native.card_metrics(ImageDraw.Draw(Image.new('RGBA',(1,1))),CARD,740,1.0,'zh')
        self.assertGreaterEqual(metric['titlefont'].size,28)
        self.assertGreaterEqual(metric['linefont'].size,19)
        self.assertGreater(metric['lineheight'],metric['linefont'].size+10)
        self.assertGreater(metric['height'],170)

    def test_persist_setting_and_browser_field(self):
        with TemporaryDirectory() as td,patch.object(config,'SETTINGS',Path(td)/'settings.json'):
            saved=config.save_settings({'text_plate_opacity':73})
            self.assertEqual(saved['text_plate_opacity'],73)
            self.assertEqual(config.get_settings()['text_plate_opacity'],73)
            with self.assertRaises(ValueError):config.save_settings({'text_plate_opacity':101})
        html=Path(__file__).with_name('gui.py').read_text(encoding='utf8')
        self.assertIn('memberTextPlateOpacity',html)
        self.assertIn('setMemberReadablePreset()',html)
        self.assertIn('text_plate_opacity',html)

if __name__=='__main__':unittest.main()
