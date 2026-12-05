"""Layout and serialization regression checks. Actual WM_SIZING needs Windows."""
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from PIL import Image, ImageDraw
import member_projection as settings
from member_native_overlay import card_metrics, _layout, render_image

CARD={'id':'u1','name':'日本語昵称 👩🏽‍💻 🇯🇵 こんにちは','tags':['Lv40','常客'],
      'lines':['上一次活动发生在东京时间 2026年11月17日，这是一条非常长的历史说明，需要自动换行，而不是仅仅显示第一行。','以前进入过12次直播。']}
class Resize322Tests(unittest.TestCase):
    def test_save_settings_and_reject_invalid(self):
        with tempfile.TemporaryDirectory() as d,patch.object(settings,'SETTINGS',Path(d)/'cfg.json'):
            result=settings.save_settings({'resize_mode':'proportional','card_extra_height':88,'card_body_lines':6,'card_name_lines':4})
            saved=settings.get_settings()
            self.assertEqual(saved['resize_mode'],'proportional')
            self.assertEqual(saved['card_extra_height'],88)
            for bad in ({'resize_mode':'scale-everything'}, {'card_body_lines':8}, {'card_extra_height':241}):
                with self.assertRaises(ValueError):settings.save_settings(bad)
    def test_each_card_grows_without_changing_fonts(self):
        d=ImageDraw.Draw(Image.new('RGBA',(1,1)))
        a=card_metrics(d,CARD,740,1,'zh',cfg={'card_extra_height':0,'card_body_lines':3})
        b=card_metrics(d,CARD,740,1,'zh',cfg={'card_extra_height':100,'card_body_lines':3})
        self.assertEqual(b['height']-a['height'],100)
        self.assertEqual(a['linefont'].size,b['linefont'].size)
        self.assertEqual(a['nameheight'],b['nameheight'])
    def test_more_lines_are_not_squeezed(self):
        d=ImageDraw.Draw(Image.new('RGBA',(1,1)))
        tight=card_metrics(d,CARD,480,1,'zh',cfg={'card_body_lines':1,'card_name_lines':1})
        expanded=card_metrics(d,CARD,480,1,'zh',cfg={'card_body_lines':7,'card_name_lines':4})
        self.assertGreaterEqual(len(expanded['lines']),len(tight['lines']))
        self.assertGreater(expanded['height'],tight['height'])
    def test_layout_respects_full_card_height(self):
        cfg={'language':'zh','card_extra_height':100,'card_body_lines':7,'active_background_opacity':94}
        coords,_,_=_layout(500,250,[CARD],cfg)
        self.assertEqual(coords,[]) # overflow queued, not squashed to fit
        im=render_image(780,620,dict(cards=[CARD],settings=cfg))
        self.assertEqual(im.getpixel((0,0))[3],0)
        self.assertGreater(im.getbbox()[3],200)
    def test_frame_mode_does_not_implicitly_change_fonts(self):
        cfg={'language':'zh','resize_mode':'frame','display_scale':100}
        a=_layout(540,500,[CARD],cfg)[0][0][1]['titlefont'].size
        b=_layout(880,500,[CARD],cfg)[0][0][1]['titlefont'].size
        self.assertEqual(a,b)
if __name__=='__main__':unittest.main()
