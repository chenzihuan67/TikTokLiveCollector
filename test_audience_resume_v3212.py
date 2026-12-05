"""Tests for the real-world 70k-UID snapshot failure: auto-scanner, live pause, resume."""
from contextlib import closing
import gzip
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import history_database as history
import audience_analytics as audience


class AudienceResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='audience_resume_')
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.root = root
        self.arc = root/'record';self.arc.mkdir()
        for ob, field, value in ((history, 'BASE', root),
                                 (history, 'CONFIG', root/'history.json')):
            p = patch.object(ob,field,value)
            p.start();self.addCleanup(p.stop)
        history._DEFAULT_ROOT = str(self.arc)
        history._ACTIVITY = lambda: False
        history._STATE['running'] = False
        history._STOP.clear()
        audience._STOP.clear()
        history.set_auto_scan_guard(audience.snapshot_in_progress)
        cfg = history._load_config()
        cfg.update(db_path=str(root/'test.sqlite3'),archive_roots=[str(self.arc)])
        history._save_config(cfg)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        audience._STOP.set()
        for _ in range(200):
            if not audience._STATE['running']:break
            time.sleep(.01)
        audience._STOP.clear()
        history._ACTIVITY = lambda:False
        history._STATE['running'] = False
        history.set_auto_scan_guard(None)

    def make_events(self,n, import_archive=True):
        f=self.arc/'events_canonical.jsonl.gz'
        with gzip.open(f,'wb') as z:
            for i in range(n):
                d={'kind':'comment', 'msg_id':f'msg-{i}',
                   'target':'@example_creator', 'room_id':'room-123',
                   'captured_at':'2026-11-20T19:00:00+09:00',
                   'structured':{'type':'comment','user':{'user_id':str(100000+i),
                       'nickname':f'观众{i}'},'message':'こんにちは'}}
                z.write((json.dumps(d,ensure_ascii=False)+'\n').encode())
        if import_archive:
            self.assertTrue(history.scan())

    def await_condition(self,condition,limit=15):
        expiry=time.monotonic()+limit
        while time.monotonic()<expiry:
            if condition():return True
            time.sleep(.03)
        return False

    def test_live_progresses_without_publishing_partial_snapshot(self):
        self.make_events(300)
        native = audience._analyse
        def slow(*a,**k):
            time.sleep(.003)
            return native(*a,**k)
        with patch.object(audience,'_analyse',slow):
            self.assertTrue(audience.start_snapshot(force=True))
            self.assertTrue(self.await_condition(lambda:audience._STATE['processed']>=35))
            history._ACTIVITY = lambda:True
            position = audience._STATE['processed']
            self.assertTrue(self.await_condition(lambda:audience._STATE['processed'] > position))
            self.assertFalse(audience.overview('@example_creator')['ready'])
            self.assertTrue(self.await_condition(lambda:not audience._STATE['running']))
        status=audience.snapshot_status()
        self.assertEqual(status['worker']['error'],'')
        self.assertFalse(status['worker']['paused_for_live'])
        self.assertIsNone(status['pending'])
        result=audience.overview('@example_creator')
        self.assertTrue(result['ready'])
        self.assertEqual(result['total'],300)

    def test_restart_resumes_checkpoint_without_restarting_from_zero(self):
        self.make_events(220)
        native = audience._analyse
        def slow(*a,**k):
            time.sleep(.004)
            return native(*a,**k)
        with patch.object(audience,'_analyse',slow):
            self.assertTrue(audience.start_snapshot(force=True))
            self.assertTrue(self.await_condition(lambda:audience._STATE['processed']>=65))
            audience._STOP.set()
            self.assertTrue(self.await_condition(lambda:not audience._STATE['running']))
            state=audience.snapshot_status()
            self.assertIsNotNone(state['pending'])
            progressed=state['pending']['processed']
            self.assertGreaterEqual(progressed,50)
            self.assertFalse(audience.overview('@example_creator')['ready'])
            audience._STOP.clear()
            self.assertTrue(audience.start_snapshot(force=True))
            self.assertTrue(self.await_condition(lambda:audience._STATE['processed']>=progressed))
            self.assertTrue(self.await_condition(lambda:not audience._STATE['running']))
        self.assertEqual(audience.snapshot_status()['worker']['error'],'')
        self.assertEqual(audience.overview('@example_creator')['total'],220)
        self.assertIsNone(audience.snapshot_status()['pending'])

    def test_changed_canonical_revision_invalidates_unpublished_stage(self):
        self.make_events(260)
        native=audience._analyse
        def slow(*a, **k):
            time.sleep(.003)
            return native(*a, **k)
        with patch.object(audience,'_analyse',slow):
            self.assertTrue(audience.start_snapshot(force=True))
            self.assertTrue(self.await_condition(lambda:audience._STATE['processed']>=40))
            history._STATE['running']=True
            self.assertTrue(self.await_condition(lambda:audience._STATE['paused_for_live']))
            # Simulate a manual CLEAN/canonical import that has changed active
            # source revision while the snapshot is safely suspended.
            self.make_events(261,import_archive=False)
            with closing(history._connect(history._load_config())) as db:
                self.assertTrue(history._import_one(db,self.arc/'events_canonical.jsonl.gz',force=True))
            history._STATE['running']=False
            self.assertTrue(self.await_condition(lambda:not audience._STATE['running'],limit=20))
        self.assertEqual(audience.snapshot_status()['worker']['error'],'')
        self.assertEqual(audience.overview('@example_creator')['total'],261)
        self.assertIsNone(audience.snapshot_status()['pending'])

    def test_superseded_cursor_cannot_overwrite_a_checkpoint(self):
        self.make_events(30)
        with closing(history._connect(history._load_config())) as db:
            audience._tables(db)
            allowed, signature = audience._source_plan(db)
            ids = audience._eligible_uids(db, allowed)
            job = audience._start_or_resume(db, signature, ids)
            gen = job['generation']
            audience._checkpoint(db, gen, None, ids[0], 1, 0, [], [])
            with self.assertRaises(audience._JobMoved):
                audience._checkpoint(db, gen, None, ids[1], 2, 0, [], [])
            self.assertEqual(audience._pending_job(db)['last_uid'], ids[0])
            self.assertFalse(db.in_transaction)

    def test_snapshot_does_not_merge_missing_and_named_targets(self):
        self.make_events(1)
        db = history._connect(history._load_config())
        try:
            with db:
                db.execute("""INSERT INTO observations
                    (revision_id,line_no,row_sha256,event_time,room_id,user_id,event_kind,parse_state,raw_line)
                    SELECT revision_id,2,row_sha256,event_time,room_id,user_id,event_kind,parse_state,raw_line
                    FROM observations WHERE line_no=1""")
        finally:
            db.close()
        self.assertTrue(audience.start_snapshot(force=True))
        self.assertTrue(self.await_condition(lambda:not audience._STATE['running']))
        result = audience.overview()
        self.assertEqual(result['total'], 2)
        self.assertEqual({row['target']: row['comments'] for row in result['rows']},
                         {'': 1, '@example_creator': 1})

    def test_manual_import_pauses_and_source_change_rebuilds(self):
        self.make_events(240)
        native=audience._analyse
        def slow(*a,**k):
            time.sleep(.004)
            return native(*a,**k)
        with patch.object(audience,'_analyse',slow):
            self.assertTrue(audience.start_snapshot(force=True))
            self.assertTrue(self.await_condition(lambda:audience._STATE['processed']>=35))
            # Model a manual history scan in progress without modifying capture.
            history._STATE['running']=True
            self.assertTrue(self.await_condition(lambda:audience._STATE['paused_for_live']))
            self.assertIn('历史数据库',audience._STATE['pause_reason'])
            history._STATE['running']=False
            self.assertTrue(self.await_condition(lambda:not audience._STATE['running']))
        self.assertEqual(audience.snapshot_status()['worker']['error'],'')
        self.assertEqual(audience.overview('@example_creator')['total'],240)


if __name__ == '__main__':
    unittest.main(verbosity=2)
