"""Check member preview transparency, persistence, and protection of old settings."""
import unittest, tempfile, json
from pathlib import Path
from unittest.mock import patch
import member_projection as mp

class MemberOpacityTests(unittest.TestCase):
    def test_defaults_and_migration(self):
        with tempfile.TemporaryDirectory() as td,patch.object(mp,'SETTINGS',Path(td)/'member.json'):
            (Path(td)/'member.json').write_text('{"min_user_level":35,"language":"ja"}',encoding='utf8')
            d=mp.get_settings()
            self.assertEqual(d['min_user_level'],35)
            self.assertEqual(d['idle_window_opacity'],100)
            self.assertEqual(d['active_window_opacity'],100)
            self.assertEqual(d['idle_background_opacity'],0)  # native overlay: clear by default
            self.assertEqual(d['active_content_opacity'],100)
            self.assertEqual(d['trigger_kinds'],['join'])
    def test_saved_all_six_channels(self):
        with tempfile.TemporaryDirectory() as td,patch.object(mp,'SETTINGS',Path(td)/'member.json'):
            settings={
                'idle_window_opacity':0,'idle_background_opacity':0,'idle_content_opacity':0,
                'active_window_opacity':68,'active_background_opacity':47,'active_content_opacity':92,
                'language':'zh','window_width':420,'window_height':270}
            mp.save_settings(settings)
            d=mp.get_settings()
            for k,v in settings.items():self.assertEqual(d[k],v)
            self.assertEqual(json.loads((Path(td)/'member.json').read_text('utf8'))['active_content_opacity'],92)
    def test_invalid_opacity_rejected_and_no_partial_write(self):
        with tempfile.TemporaryDirectory() as td,patch.object(mp,'SETTINGS',Path(td)/'member.json'):
            for k in ('idle_window_opacity','active_background_opacity','idle_content_opacity'):
                for v in (-1,101,'bad'):
                    with self.subTest(key=k,value=v),self.assertRaises(ValueError):mp.save_settings({k:v})
            self.assertFalse((Path(td)/'member.json').exists())
    def test_non_windows_os_unavailable_is_explicit(self):
        import sys
        if sys.platform!='win32':
            self.assertEqual(mp.set_popup_opacity(53122,50)['reason'],'native_opacity_requires_windows')

if __name__=='__main__':unittest.main()
