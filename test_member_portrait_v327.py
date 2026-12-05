import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from html.parser import HTMLParser

from PIL import Image, ImageDraw
import member_native_overlay as overlay
import member_projection as settings
import member_native_runtime as runtime


class Inputs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        field = dict(attrs)
        if tag == 'input' and 'id' in field:
            self.fields[field['id']] = field


class PortraitTests(unittest.TestCase):
    def test_resize_then_move_before_save_and_retry(self):
        updates = overlay.GeometryUpdates()
        resized = dict(x=12, y=20, width=783, height=487, display_scale=113)
        updates.submit(resized, True, True)
        first = updates.pending()
        updates.submit(dict(resized, x=-900), False, True)
        updates.acknowledge(first[0])
        revision, position, patch = updates.pending()
        self.assertEqual(position, {'x':-900,'y':20})
        self.assertEqual(patch, dict(window_width=783, window_height=487, display_scale=113))
        self.assertEqual(updates.pending(), (revision, position, patch))
        updates.acknowledge(revision)
        self.assertIsNone(updates.pending())

    def test_remember_dimensions_off_keeps_only_intentional_zoom(self):
        updates = overlay.GeometryUpdates()
        updates.submit(dict(x=1,y=2,width=800,height=500,display_scale=103), True, False)
        self.assertEqual(updates.pending()[2], {'display_scale':103})

    def test_proportional_drag_at_zoom_limits(self):
        for scale, delta in ((60,-250),(400,500)):
            bounds = (0,0,780+delta,480+delta)
            rect, ratio = overlay.projected_resize_rect(bounds,8,780,480,base_scale=scale)
            self.assertEqual((rect,ratio), ((0,0,780,480),1))
        # A previously capped 200%-zoom card is now allowed to grow to 400%.
        rect, ratio=overlay.projected_resize_rect((0,0,1280,980),8,780,480,base_scale=200)
        self.assertGreater(ratio,1)
        self.assertGreater(rect[2],780)

    def test_ui_backend_render_agree_on_portrait_and_odd_dimensions(self):
        parser=Inputs()
        parser.feed(Path(__file__).with_name('gui.py').read_text().split("HTML = r'''")[1].split("'''")[0])
        values={'memberWindowWidth':617,'memberWindowHeight':1920,'memberDisplayScale':113}
        for name, value in values.items():
            field=parser.fields[name]
            self.assertTrue(int(field['min'])<=value<=int(field['max']))
            self.assertEqual((value-int(field['min']))%int(field['step']),0)
        with TemporaryDirectory() as td, patch.object(settings,'SETTINGS',Path(td)/'config.json'):
            cfg=settings.save_settings(dict(window_width=617,window_height=1920,display_scale=113))
            with patch.object(runtime,'_viewport',(0,0)):
                runtime.set_viewport(617,1920)
                self.assertEqual(runtime.status()['viewport'],(617,1920))
            self.assertEqual(overlay.render_image(617,1920,{'settings':cfg}).size,(617,1920))

    def test_narrow_large_badge_gets_own_row(self):
        card={'name':'春風のアレックス','tags':['Lv100'],'lines':['入室しました']}
        m=overlay.card_metrics(ImageDraw.Draw(Image.new('RGBA',(1,1))),card,292,2,'ja',
                               cfg={'name_font_size':42,'meta_font_size':36})
        self.assertGreater(m['badge_row'],m['badge_height'])
        self.assertGreaterEqual(m['height'],len(m['name'])*m['nameheight']+m['badge_row']+m['lineheight'])

    def test_historical_level_retains_evidence_label(self):
        for lang,tag,prefix in [('zh','上次记录的等级 31','上次'),('ja','前回記録したレベル 31','前回'),('en','Previously recorded level 31','Prior')]:
            m=overlay.card_metrics(ImageDraw.Draw(Image.new('RGBA',(1,1))),{'name':'A','tags':[tag]},700,1,lang)
            self.assertEqual(m['level'],prefix+' Lv31')
