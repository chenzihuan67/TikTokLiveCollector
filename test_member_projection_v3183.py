import unittest
from unittest.mock import patch
import tempfile
from pathlib import Path
import member_projection

class MemberProjectionTests(unittest.TestCase):
    def test_slim_event_stable_id_and_unknown_level(self):
        e={'kind':'envelope','captured_at':'2026-11-16T19:05:00+09:00','structured':{'envelope':{'sender_user_id':'1234567','sender_name':'山田🌸'}}}
        row=member_projection.slim_event(e)
        self.assertEqual(row['uid'],'1234567')
        self.assertIsNone(row['user_level'])
        self.assertEqual(row['nickname'],'山田🌸')
    def test_never_infer_uid_from_nickname(self):
        self.assertIsNone(member_projection.slim_event({'structured':{'user':{'nickname':'Alice','user_level':99}},'kind':'join'}))
    def test_event_user_level_preserves_zero(self):
        self.assertEqual(member_projection.slim_event({'kind':'join','structured':{'user':{'user_id':'01','user_level':0,'fan_club_level':0}}})['user_level'],0)
    def test_config_roundtrip_and_boolean_validation(self):
        with tempfile.TemporaryDirectory() as td,patch.object(member_projection,'SETTINGS',Path(td)/'member_projection.json'):
            self.assertEqual(member_projection.get_settings()['language'],'ja')
            r=member_projection.save_settings({'language':'zh','min_user_level':32,'show_previous_time':False})
            self.assertEqual(r['min_user_level'],32)
            self.assertFalse(member_projection.get_settings()['show_previous_time'])
            with self.assertRaises(ValueError):member_projection.save_settings({'duration_seconds':120})
            with self.assertRaises(ValueError):member_projection.save_settings({'show_previous_time':'false'})

if __name__=='__main__':unittest.main()
