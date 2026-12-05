"""Cross-session user activity test: cursor pagination, event filters and partial treasure facts."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import history_database as db

class CrossSessionActivity(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.arc=self.root/'archive';self.arc.mkdir()
        p1=patch.object(db,'BASE',self.root);p1.start();self.addCleanup(p1.stop)
        p2=patch.object(db,'CONFIG',self.root/'config'/'history_database.json');p2.start();self.addCleanup(p2.stop)
        db._DEFAULT_ROOT=str(self.arc);db._STOP.clear();db._ACTIVITY=lambda:False
        cfg=db._load_config();cfg['archive_roots']=[str(self.arc)];cfg['db_path']=str(self.root/'state'/'db.sqlite3');db._save_config(cfg)
    def make(self):
        rows=[]
        kinds=['join','comment','gift','envelope','comment','like','follow','share','unknown']
        for i,k in enumerate(kinds):
            rows.append({'target':'@a','room_id':'r'+str(1+i//3),'collector_session_id':'run'+str(1+i//3),
              'captured_at':f'2026-11-15T10:00:00+09:00','kind':k,'msg_id':str(i),
              'structured':{'type':k,'user':{'user_id':'42','nickname':'🐈🐻','user_level':31},
                 'gift':{'gift_id':'222','quantity':3,'diamond_count':None},
                 'envelope':{'envelope_id':'gift-box','sender_user_id':'42','diamond_count':None},
                 'message':'💬'+str(i)}})
        rows.append({'target':'@a','room_id':'r4','captured_at':'2026-11-15T11:00:00+09:00','kind':'comment',
                     'structured':{'type':'comment','user':{'user_id':'99','nickname':'🐈🐻'},'message':'different UID same name'}})
        return rows
    def write(self,rows):
        with gzip.open(self.arc/'events_clean.jsonl.gz','wb') as f:
            for r in rows:f.write(json.dumps(r,ensure_ascii=False).encode()+b'\n')
    def test_pages_filters_and_unknowns(self):
        self.write(self.make());self.assertTrue(db.scan())
        all_rows=[];cur=None
        for _ in range(10):
            result=db.user_events('42',target='@a',limit=2,cursor=cur)
            all_rows.extend(result['events'])
            cur=result['next_cursor']
            if not cur:break
        self.assertEqual(len(all_rows),9)
        self.assertEqual(len({x['id'] for x in all_rows}),9)
        self.assertEqual(len(db.user_events('42',event_type='comment')['events']),2)
        treasure=db.user_events('42',event_type='treasure_box')['events']
        self.assertEqual(len(treasure),1)
        self.assertEqual(treasure[0]['record']['structured']['envelope']['diamond_count'],None)
        self.assertEqual(db.user_events('42',session='r2')['events'][0]['room_id'],'r2')
        self.assertEqual(len(db.user_events('99')['events']),1)
        self.assertEqual(len(db.user_events('42',target='@b')['events']),0)
    def test_revision_changes_not_double_counted(self):
        old=self.make();self.write(old);db.scan();self.write(old+[{**old[0],'msg_id':'extra'}]);db.scan()
        self.assertEqual(len(db.user_events('42',limit=50)['events']),10)
    def test_invalid_cursor_and_initial_empty(self):
        self.assertTrue(db.user_events('42')['not_initialized'])
        self.write(self.make());db.scan()
        with self.assertRaisesRegex(ValueError,'分页标记无效'):
            db.user_events('42',cursor='not-base64')
        with self.assertRaisesRegex(ValueError,'不支持的事件类型'):
            db.user_events('42',event_type='arbitrary')

if __name__=='__main__':unittest.main(verbosity=2)
