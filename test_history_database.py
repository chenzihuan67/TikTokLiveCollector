"""Integrated cross-session database non-network regression."""
from __future__ import annotations
import gzip
import json
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import history_database as db


class DatabaseIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='tlc_hist_test_')
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.arc=self.root/'archive';self.arc.mkdir()
        self.db_path=self.root/'store'/'history.sqlite3'
        self.patchbase=patch.object(db,'BASE',self.root);self.patchbase.start();self.addCleanup(self.patchbase.stop)
        self.patchcfg=patch.object(db,'CONFIG',self.root/'config'/'history_database.json');self.patchcfg.start();self.addCleanup(self.patchcfg.stop)
        db._DEFAULT_ROOT=str(self.arc);db._STOP.clear();db._ACTIVITY=lambda:False
        cfg=db._load_config();cfg['db_path']=str(self.db_path);cfg['archive_roots']=[str(self.arc)]
        db._save_config(cfg)
    def records(self):
        return [
          {'room_id':'room1','target':'@a','captured_at':'2026-11-12T10:00:00+09:00','kind':'join','collector_session_id':'s1',
           'structured':{'type':'join','user':{'user_id':'9001','nickname':'🐈✨','user_level':32}}},
          {'room_id':'room1','target':'@a','captured_at':'2026-11-12T10:02:00+09:00','kind':'comment','collector_session_id':'s1',
           'structured':{'type':'comment','user':{'user_id':'9001','nickname':'🐈✨'},'message':'こんにちは🐻'}},
          {'room_id':'room1','target':'@a','captured_at':'2026-11-12T10:04:00+09:00','kind':'envelope','collector_session_id':'s1',
           'structured':{'type':'envelope','envelope':{'envelope_id':'box-1','sender_user_id':'9001','diamond_count':None}}},
          {'room_id':'room2','target':'@a','captured_at':'2026-11-15T10:00:00+09:00','kind':'join','collector_session_id':'s2',
           'structured':{'type':'join','user':{'user_id':'9001','nickname':'🐈✨','user_level':33}}},
        ]
    def write_rows(self,rows,filename='events_clean.jsonl.gz'):
        path=self.arc/filename
        with gzip.open(path,'wb') as f:
            for row in rows:f.write(json.dumps(row,ensure_ascii=False).encode('utf-8')+b'\n')
        return path
    def test_incremental_history_unknown_preserved_and_revisions(self):
        path=self.write_rows(self.records())
        self.assertTrue(db.scan())
        result=db.user_history('9001',target='@a',exclude_room='room2')
        self.assertEqual(len(result['history']),1)
        self.assertEqual(result['history'][0]['comments'],1)
        self.assertEqual(result['history'][0]['treasure_observations'],1)
        self.assertEqual(db.status()['events'],4)
        self.assertTrue(db.scan());self.assertEqual(db._STATE['files_imported'],0)
        altered=self.records()+[{'kind':'unknown','room_id':'room2','target':'@a','structured':{'unexpected':'💡'}}]
        self.write_rows(altered)
        self.assertTrue(db.scan());self.assertEqual(db.status()['events'],5)
        with closing(sqlite3.connect(self.db_path)) as cn, cn:
            self.assertEqual(cn.execute('SELECT COUNT(*) FROM revisions WHERE status="complete"').fetchone()[0],2)
            self.assertEqual(cn.execute('SELECT COUNT(*) FROM observations').fetchone()[0],9)
            raw=cn.execute("SELECT raw_line FROM observations WHERE event_kind='unknown'").fetchone()[0]
            self.assertIn('💡'.encode(),raw)
        self.assertEqual(len(db.user_history('9001')['history']),2)
    def test_invalid_json_retains_original_raw_bytes(self):
        raw=b'{"bad":\xff\xfe}\n'
        path=self.arc/'events_clean.jsonl'
        path.write_bytes(raw)
        db.scan()
        with closing(sqlite3.connect(self.db_path)) as cn, cn:
            parsed=cn.execute('SELECT raw_line,parse_state FROM observations').fetchone()
            self.assertEqual(parsed,(raw,'invalid_json'))
    def test_database_move_offline_and_live_block(self):
        self.write_rows(self.records());db.scan()
        new=str(self.root/'newplace'/'history2.sqlite3')
        db.configure({'db_path':new})
        self.assertEqual(db.status()['events'],4)
        self.assertTrue(self.db_path.exists())
        db._ACTIVITY=lambda:True
        with self.assertRaisesRegex(ValueError,'直播期间禁止迁移'):
            db.configure({'db_path':str(self.root/'should_not_exist.db')})
    def test_alert_once_per_session(self):
        self.write_rows(self.records());db.scan()
        db.configure({'alerts_enabled':True,'min_user_level':25})
        a=db.evaluate_visit('9001','room3','@a',33,session='session-new')
        self.assertTrue(a['notify']);self.assertEqual(a['history']['history'][0]['room_id'],'room2')
        self.assertFalse(db.evaluate_visit('9001','room3','@a',33,session='session-new')['notify'])
        self.assertFalse(db.evaluate_visit('9002','room3','@a',10,session='session-new')['notify'])
    def test_import_pauses_for_live(self):
        self.write_rows(self.records())
        count=[0]
        def live():
            count[0]+=1
            return count[0]<3
        db._ACTIVITY=live
        self.assertTrue(db.scan());self.assertEqual(db.status()['events'],4)

if __name__=='__main__':unittest.main(verbosity=2)
