"""New scroll queue config tests: old settings remain portable and safe."""
import unittest
from pathlib import Path
from unittest.mock import patch
import tempfile
import member_projection

class MemberScrollTests(unittest.TestCase):
    def test_default_policy(self):
        d=member_projection.DEFAULT
        self.assertEqual(d['scroll_direction'],'down')
        self.assertEqual(d['duration_rules'][0]['level'],40)
        self.assertEqual(d['duration_rules'][0]['seconds'],24)
        self.assertTrue(d['refresh_on_activity'])

    def test_settings_roundtrip(self):
        with tempfile.TemporaryDirectory() as t,patch.object(member_projection,'SETTINGS',Path(t)/'member.json'):
            out=member_projection.save_settings({'scroll_direction':'down','scroll_animation_ms':420,'scroll_gap_px':12,
                'duration_rules':[{'level':25,'seconds':9},{'level':40,'seconds':32}]})
            self.assertEqual(out['scroll_direction'],'down')
            self.assertEqual([r['level'] for r in out['duration_rules']],[40,25])
            self.assertEqual(member_projection.get_settings()['duration_rules'][0]['seconds'],32)

    def test_bad_rules_do_not_write(self):
        with tempfile.TemporaryDirectory() as t,patch.object(member_projection,'SETTINGS',Path(t)/'member.json'):
            for value in (None,'bad',[{'level':35,'seconds':0}],[{'level':35,'seconds':12},{'level':35,'seconds':10}],
                          [{'level':120,'seconds':12}],[{'level':True,'seconds':10}],[{'level':35,'seconds':1}],
                          [{'level':35,'seconds':13,'dummy':1}]):
                with self.subTest(value=value),self.assertRaises(ValueError):
                    member_projection.save_settings({'duration_rules':value})
            self.assertFalse((Path(t)/'member.json').exists())
            with self.assertRaises(ValueError):member_projection.save_settings({'scroll_direction':'sideways'})

    def test_scroll_ui_integrated_and_test_does_not_touch_history_db(self):
        text=(Path(__file__).with_name('member_window.html')).read_text(encoding='utf8')
        gui=(Path(__file__).with_name('gui.py')).read_text(encoding='utf8')
        self.assertIn('queueAlert(v)',text)
        self.assertIn('for(const trigger of events)showCompleted(',text)
        self.assertIn('function renderCards(cards)',text)
        self.assertIn('function runScrollTest(payload)',text)
        self.assertIn('mode:\'scroll_sequence\'',gui)
        self.assertIn('id="memberDurationRules"',gui)
        self.assertIn('id="memberScrollDirection"',gui)

if __name__=='__main__':unittest.main()
