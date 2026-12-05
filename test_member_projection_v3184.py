"""Member projection settings/identity regressions introduced in v3.18.4."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import member_projection

class MemberDisplayV3184Tests(unittest.TestCase):
    def test_join_only_default_and_independent_size(self):
        self.assertEqual(member_projection.DEFAULT['trigger_kinds'],['join'])
        self.assertEqual(member_projection.DEFAULT['repeat_joins'],True)
        self.assertEqual(member_projection.DEFAULT['duplicate_join_seconds'],2)
        self.assertEqual(member_projection.DEFAULT['repeat_on_trigger'],False)
        self.assertEqual(member_projection.DEFAULT['window_width'],780)
        self.assertEqual(member_projection.DEFAULT['window_height'],480)
        self.assertEqual(member_projection.DEFAULT['display_scale'],100)
    def test_save_event_types_and_dimensions(self):
        with tempfile.TemporaryDirectory() as td,patch.object(member_projection,'SETTINGS',Path(td)/'config.json'):
            saved=member_projection.save_settings({'trigger_kinds':['join','gift','treasure_box'],'window_width':420,'window_height':270,'display_scale':125,'repeat_on_trigger':True,'repeat_cooldown_seconds':180,'repeat_joins':False,'duplicate_join_seconds':1})
            self.assertEqual(saved['trigger_kinds'],['join','gift','treasure_box'])
            self.assertEqual(member_projection.get_settings()['window_width'],420)
            self.assertTrue(member_projection.get_settings()['repeat_on_trigger'])
            self.assertFalse(member_projection.get_settings()['repeat_joins'])
            self.assertEqual(member_projection.get_settings()['display_scale'],125)
    def test_invalid_trigger_kind_rejected(self):
        with tempfile.TemporaryDirectory() as td,patch.object(member_projection,'SETTINGS',Path(td)/'config.json'):
            for wrong in (['foo'],['join','join'],'join',None,[5]):
                with self.subTest(wrong=wrong),self.assertRaises(ValueError):
                    member_projection.save_settings({'trigger_kinds':wrong})
            for wrong in (0,4,601):
                with self.subTest(cooldown=wrong),self.assertRaises(ValueError):
                    member_projection.save_settings({'repeat_cooldown_seconds':wrong})
    def test_old_member_settings_migrate_to_join_default(self):
        with tempfile.TemporaryDirectory() as td,patch.object(member_projection,'SETTINGS',Path(td)/'config.json'):
            (Path(td)/'config.json').write_text('{"show_only_joins":false,"min_user_level":30}',encoding='utf8')
            config=member_projection.get_settings()
            self.assertEqual(config['trigger_kinds'],['join'])
            self.assertEqual(config['min_user_level'],30)
            self.assertNotIn('show_only_joins',config)
            self.assertTrue(config['repeat_joins'])
    def test_join_message_id_kept_for_deduplication(self):
        e={'kind':'join','msg_id':'987654321','structured':{'user':{'user_id':'12'}}}
        self.assertEqual(member_projection.slim_event(e)['msg_id'],'987654321')
    def test_missing_user_id_never_identifies_by_nickname(self):
        self.assertIsNone(member_projection.slim_event({'kind':'join','structured':{'user':{'nickname':'A','user_level':34}}}))
    def test_legacy_envelope_kind_has_sender(self):
        e={'kind':'envelope','structured':{'envelope':{'sender_user_id':'999','sender_name':'gift'}}}
        self.assertEqual(member_projection.slim_event(e)['uid'],'999')

if __name__=='__main__':unittest.main()
