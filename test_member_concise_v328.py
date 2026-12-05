import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image, ImageDraw
import member_projection as mp
import member_native_runtime as rt
import member_unicode as uni
from test_member_native_runtime_v3192 import fixture


class ConciseAlerts(unittest.TestCase):
    def test_new_install_and_upgrade(self):
        with tempfile.TemporaryDirectory() as td, patch.object(mp,'SETTINGS',Path(td)/'settings.json'):
            self.assertTrue(mp.get_settings()['concise_alerts'])
            mp.SETTINGS.write_text(json.dumps({'display_scale':113}))
            self.assertFalse(mp.get_settings()['concise_alerts'])
            mp.save_settings({'concise_alerts':True})
            self.assertEqual(mp.get_settings()['display_scale'],113)

    def test_first_join_repeat_and_selected_gift(self):
        cfg=dict(mp.DEFAULT,language='ja',concise_alerts=True,show_previous_time=False)
        for kind,count,expected in [('join',1,'入室 · '),('join',2,'この配信で2回目の入室'),('gift',1,'ギフトを送りました')]:
            tags,lines=rt._line_set('frequent',35,None,fixture(),cfg,{},kind,count)
            self.assertIn(expected,' '.join(tags+lines))
            self.assertFalse(any('2026/' in s for s in tags+lines))
        tags,_=rt._line_set('unrecorded',None,None,{},cfg,{},'join',1)
        self.assertIn('過去の記録なし',' '.join(tags))
        self.assertNotIn('初来訪',' '.join(tags))

    def test_japanese_wrap_and_mixed_names(self):
        d=ImageDraw.Draw(Image.new('RGBA',(1,1)))
        for text,first in [('あいう、えお','あい'),('あい「うえ','あい'),('猫 Alex さん','猫 ')]:
            limit=uni.text_width(d,'あいう',20,'ja')+0.5
            if 'Alex' in text:limit=uni.text_width(d,'猫 Al',20,'ja')+0.5
            lines=uni.wrap_text(d,text,20,limit,10,'ja')
            self.assertEqual(lines[0],first)
            self.assertEqual(''.join(lines),text)
            self.assertTrue(all(uni.text_width(d,l,20,'ja')<=limit for l in lines))

    def test_replace_sample_preserves_real_card(self):
        rt.stop()
        try:
            rt._visible.extend([{'id':'real','test':False},{'id':'held','test':True}])
            rt.preview({'force':True,'mode':'scroll_sequence','replace_test_cards':True})
            self.assertEqual([c['id'] for c in rt._visible],['real'])
            self.assertEqual(len(rt._previews),6)
        finally:rt.stop()
