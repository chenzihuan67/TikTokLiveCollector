import json
import unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import history_database as db
import member_native_runtime as runtime
import member_projection as settings


class HistoryFactsTests(unittest.TestCase):
    def test_same_room_restarts_missing_ids_and_current_room(self):
        with TemporaryDirectory() as td:
            root=Path(td)
            cfg={'db_path':str(root/'history.sqlite')}
            conn=db._connect(cfg)
            now=datetime.now(timezone.utc)
            def record(day,room,kind,session='x',user='A'):
                return dict(user_id=user,room_id=room,collector_session_id=session,target='T',kind=kind,
                            event_time=(now-timedelta(days=day)).isoformat(),message='アンコール！')
            records=[record(35,'r1','comment'),record(4,'r1','gift'),record(2,'r1','gift','restart'),
                     record(1,'r2','comment'),record(0,'live','gift','live'),record(0,'r3','gift',user='B'),
                     record(0,None,'like','orphan'),record(0,None,'gift','live')]
            path=root/'events_clean.jsonl'
            path.write_text('\n'.join(json.dumps(row) for row in records))
            db._import_one(conn,path)
            conn.close()
            with patch.object(db,'_load_config',return_value=cfg):
                h=db.member_visit_profile('A','T','live','live',30)
            self.assertEqual((h['past_sessions'],h['recent_sessions'],h['recent_comment_sessions'],h['recent_gift_sessions']),(2,2,1,1))
            self.assertEqual(h['latest_comment'],'アンコール！')
            self.assertTrue(h['first_observed'].startswith((now-timedelta(days=35)).date().isoformat()))
            week=db.visit_window(h,2)
            self.assertEqual((week['recent_sessions'],week['recent_gift_sessions']),(1,0))
            self.assertEqual(db.visit_window(h,60)['recent_comment_sessions'],2)

    def test_all_fields_are_independent_of_caption_length(self):
        cfg=dict(settings.DEFAULT,show_first_observed=True,show_interaction_sessions=True,show_last_comment=True)
        e,h=runtime._make_preview(cfg,'frequent','Test')
        for concise in (True,False):
            for lang in ('ja','en','zh'):
                base=dict(cfg,language=lang,concise_alerts=concise)
                def lines(**changes):
                    return runtime._line_set('frequent',35,12,h,dict(base,**changes),e,'join',1)[1]
                full=lines()
                for field in ('show_first_observed','show_interaction_sessions','show_last_comment',
                              'show_previous_time','show_previous_stats','show_frequency','show_unknown_history'):
                    self.assertEqual(len(full)-len(lines(**{field:False})),1,(field,lang,concise))

    def test_no_history_generates_no_invented_counts_or_quotes(self):
        cfg=dict(settings.DEFAULT,show_first_observed=True,show_interaction_sessions=True,show_last_comment=True)
        _,lines=runtime._line_set('unrecorded',None,None,{},cfg,{},'join',1)
        self.assertNotIn('配信で記録',' '.join(lines))
        self.assertNotIn('コメント「',' '.join(lines))
