"""Offline User 360 regression; checks business facts and pagination, no network."""
import gzip
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import history_database as history
import audience_analytics as analytics
import audience_ui

class AudienceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='tlc_user360_')
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.arc=self.root/'records';self.arc.mkdir()
        self.dbpath=self.root/'a.db'
        for obj,attr,value in ((history,'BASE',self.root),(history,'CONFIG',self.root/'config'/'db.json')):
            p=patch.object(obj,attr,value)
            p.start();self.addCleanup(p.stop)
        history._DEFAULT_ROOT=str(self.arc)
        history._ACTIVITY=lambda:False
        history._STOP.clear()
        analytics._STOP.clear()
        cfg=history._load_config()
        cfg['db_path']=str(self.dbpath);cfg['archive_roots']=[str(self.arc)]
        history._save_config(cfg)
    def event(self,kind,at,uid='123',name='旧名',room='100',msg=None,**kwargs):
        st={'type':kind,'user':{'user_id':uid,'nickname':name,'user_level':kwargs.pop('level',12)}}
        st.update(kwargs.pop('structured',{}))
        r={'target':'@example_creator','kind':kind,'room_id':room,'collector_session_id':'sid'+room,'captured_at':at,'structured':st}
        if msg is not None:r['msg_id']=msg
        r.update(kwargs)
        return r
    def archive(self,sub,filename,items):
        path=self.arc/sub;path.mkdir(exist_ok=True,parents=True)
        with gzip.open(path/filename,'wb') as f:
            for row in items:f.write((json.dumps(row,ensure_ascii=False)+'\n').encode())
    def setup_data(self):
        a='2026-11-18T10:00:00+09:00'
        b='2026-11-19T10:00:00+09:00'
        gift=self.event('gift',a,msg='msg-a',structured={'gift':{'id':'101','name_en':'Rose','count':3,'diamond_count':100}})
        gift['structured']['user']['unique_id']='hello123'
        # Canonical archive prevents the CLEAN source from being counted twice.
        canonical=[dict(gift,canonical_event_id='can-1'),self.event('comment',b,name='新名',msg='comment-b',structured={'message':'こんにちは。'})]
        for i in range(63):
            canonical.append(self.event('like','2026-11-19T10:%02d:%02d+09:00'%(i//60,i%60),name='新名',msg='like-%d'%i))
        self.archive('s1','events_canonical.jsonl.gz',canonical)
        self.archive('s1','events_clean.jsonl.gz',canonical+[gift])
        self.archive('s1/auth','events_clean.jsonl.gz',canonical)
        # Same-second without strong ID: two real separate gifts remain separate.
        self.archive('s2','events_clean.jsonl.gz',[self.event('gift',a,room='200',structured={'gift':{'id':'101','count':1,'diamond_count':50}}),self.event('gift',a,room='200',structured={'gift':{'id':'101','count':1,'diamond_count':50}})])
        self.assertTrue(history.scan())
    def test_complete_uid_report_and_source_precedence(self):
        self.setup_data()
        r=analytics.full_report('123','@example_creator')
        self.assertTrue(r['found'])
        self.assertEqual(r['stats']['events'],67)
        self.assertEqual(r['stats']['comments'],1)
        self.assertEqual(r['stats']['gift_events'],3)
        self.assertEqual(r['stats']['sessions'],2)
        self.assertEqual({i['value'] for i in r['names']},{'旧名','新名'})
        self.assertEqual(r['current']['nickname'],'新名')
        self.assertEqual(r['handles'][0]['value'],'hello123')
        self.assertEqual(r['stats']['gift_value'],0) # No per-event confirmed price column in this synthetic input
        self.assertEqual(r['stats']['unpriced_gifts'],3)
    def test_event_paging_no_holes_and_detail(self):
        self.setup_data()
        seen=[]; cursor=''
        for _ in range(10):
            p=analytics.event_page('123','@example_creator',cursor=cursor,limit=10)
            self.assertTrue(p['events'] or not p['has_more'])
            seen += [e['id'] for e in p['events']]
            if not p['has_more']:break
            cursor=p['next_cursor']
            self.assertTrue(cursor)
        self.assertEqual(len(seen),len(set(seen)))
        self.assertEqual(len(seen),67)
        self.assertIsInstance(analytics.event_detail(seen[0])['record'],dict)
        comments=analytics.event_page('123',kind='comment',limit=10)
        self.assertEqual(len(comments['events']),1)
    def test_snapshot_ranking_and_live_guard(self):
        self.setup_data()
        self.assertTrue(analytics.start_snapshot(force=True))
        for _ in range(100):
            if not analytics.snapshot_status()['worker']['running']:break
            time.sleep(.02)
        self.assertFalse(analytics.snapshot_status()['worker']['running'])
        self.assertFalse(analytics.snapshot_status()['worker']['error'])
        top=analytics.overview('@example_creator')
        self.assertTrue(top['ready'])
        self.assertEqual(top['total'],1)
        self.assertEqual(top['rows'][0]['uid'],'123')
        self.assertEqual(top['rows'][0]['comments'],1)
        self.assertEqual(analytics.full_report('123','@example_creator')['ranking']['comments']['rank'],1)
        history._ACTIVITY=lambda:True
        self.assertTrue(analytics.start_snapshot(force=True))
        analytics._WORKER.join(5)
        self.assertFalse(analytics._STATE["error"])
    def test_jst_without_windows_tzdb(self):
        """The Windows embeddable Python does not bundle IANA tzdata."""
        import os, subprocess, sys
        code = (
            "import zoneinfo, datetime; "
            "zoneinfo.ZoneInfo = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('No tz database')); "
            "import audience_analytics as a; "
            "assert a.JST.utcoffset(None) == datetime.timedelta(hours=9); "
            "assert a._dt('2026-11-20T12:00:00Z').hour == 21"
        )
        run = subprocess.run([sys.executable, '-c', code], cwd=str(Path(__file__).parent),
                             text=True, capture_output=True, timeout=25)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_html_contract(self):
        h=audience_ui.render('a_SECRET_123')
        self.assertIn('a_SECRET_123',h)
        self.assertIn('id="userRows"',h)
        self.assertIn('data-tab="identity"',h)
        self.assertIn('/api/audience/report',h)
        self.assertIn('/api/audience/events',h)

if __name__=='__main__':unittest.main(verbosity=2)
