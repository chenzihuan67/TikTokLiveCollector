import gzip
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import closing

import history_database as h
import audience_analytics as a
import source_policy as policy


class ConcurrentHistoryTests(unittest.TestCase):
    def test_committed_session_revisions_and_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            live = root / 'active'
            live.mkdir()
            cfg = dict(db_path=str(root / 'history.sqlite'), archive_roots=[str(root)], enabled=True)
            with closing(sqlite3.connect(live / 'session.db')) as db:
                db.execute('CREATE TABLE canonical_events(canonical_id,record_json,updated_at,projection_eligible)')
                db.execute('INSERT INTO canonical_events VALUES(?,?,1,1)', ('one',json.dumps({'kind':'comment','structured':{'user':{'user_id':'123'}}})))
                db.commit()
                with patch.object(h,'_load_config',return_value=cfg), patch.object(h,'_session_path',return_value=live):
                    h._STOP.clear()
                    self.assertTrue(h.scan())
                    self.assertFalse(h._STATE['errors'])
                    self.assertTrue(a.full_report('123')['found'])
                    db.execute('UPDATE canonical_events SET updated_at=2,projection_eligible=0')
                    db.commit()
                    self.assertTrue(h.scan())
                    self.assertFalse(h._STATE['errors'])
                    self.assertFalse(a.full_report('123')['found'])

    def test_incremental_archive_and_finalized_session(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            live, older = root/'live', root/'older'
            live.mkdir()
            older.mkdir()
            cfg = dict(db_path=str(root/'db.sqlite'), archive_roots=[str(root)], enabled=True)
            def event(uid):
                return json.dumps({'kind':'comment','target':'@t','structured':{'user':{'user_id':uid}}})
            def write(folder, uid):
                with gzip.open(folder/'events_canonical.jsonl.gz','wt') as stream:
                    stream.write(event(uid)+'\n')
            write(older, 'keep')
            with closing(sqlite3.connect(live/'session.db')) as db:
                db.execute('CREATE TABLE canonical_events(canonical_id,record_json,updated_at,projection_eligible)')
                db.execute('INSERT INTO canonical_events VALUES(?,?,1,1)', ('key', event('old')))
                db.commit()
            with patch.object(h,'_load_config',return_value=cfg), patch.object(h,'_session_path',return_value=live) as active:
                h._STOP.clear()
                a._STOP.clear()
                self.assertTrue(h.scan())
                a._snapshot_worker(True)
                self.assertEqual(a.overview()['total'], 2)
                write(live,'final')
                active.return_value=None
                self.assertTrue(h.scan())
                with patch.object(a,'_analyse',wraps=a._analyse) as analyse:
                    a._snapshot_worker(True)
                    self.assertNotIn('keep',[call.args[1] for call in analyse.call_args_list])
                result = a.overview()
                self.assertEqual({row['uid'] for row in result['rows']},{'keep','final'})
                self.assertEqual([row['comments'] for row in result['rows']], [1,1])

    def test_old_default_policy_and_explicit_opt_in(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / 'sources.json'
            file.write_text(json.dumps({'schema_version':6,'sources':{'tikfinity':{'enabled':'auto'}}}))
            with patch.object(policy,'config_path',return_value=file):
                selected = {k for k,v in policy.load(True).items() if v['selected']}
                self.assertEqual(selected, {'authenticated','anonymous','direct'})
                cfg=json.loads(file.read_text())
                cfg['sources']['tikfinity']['enabled']=True
                file.write_text(json.dumps(cfg))
                self.assertTrue(policy.load(True)['tikfinity']['selected'])
