"""New MCA ledger regressions. All accounts/UIDs in these tests are synthetic."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import history_database as history
import mca_history as mca
import member_native_runtime as rt
import member_projection as mp


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.path=self.root/'ledger.sqlite'
        patcher=patch.object(mca,'location',return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        with closing(mca.connect(self.path,True)) as db,db:
            db.execute("INSERT INTO reports VALUES('hash','id','demo','2026-04-01T10:00:00','2026-04-01T11:00:00','2026-04-01','2026-04','mode',55,1,'OK','')")
            db.execute("INSERT INTO published VALUES('hash')")
            for i,slot in enumerate((None,'Cast1')):
                db.execute("INSERT INTO bills VALUES('hash',?,3,'example','nickname',?,'member',55)",(str(i),slot))
        self.body=dict(room='@demo',account='example',uid='5678901',first='2026-04-01',last='2026-04-01',proof='manual fixture')

    def test_upgrade_hides_unverified_legacy_totals_before_rebuild(self):
        uid = '5678901'
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM meta WHERE k='identity_scope_v1'")
            db.execute("INSERT INTO audience_mca_days VALUES('demo',?,'2026-04-01','2026-04-01T11:00:00',55)", (uid,))
        self.assertFalse(mca.prior(uid,'demo'))
        with closing(mca.connect(self.path, True)) as db:
            row = db.execute("SELECT identity,coins FROM audience_mca").fetchone()
            self.assertEqual(tuple(row), ('@example',55))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM bills").fetchone()[0],2)
        self.assertFalse(mca.profile(uid,'demo')['account_days'])

    def test_account_does_not_identify_uid(self):
        self.assertFalse(mca.profile('5678901','demo')['days'])
        self.assertEqual(mca.overview({'room':'demo'})['monthly'][0]['coins'],55)
        mca.link(self.body)
        report=mca.profile('5678901','demo')
        self.assertEqual(report['monthly'][0]['coins'],55)
        self.assertEqual(report['days'],['2026-04-01'])
        self.assertFalse(mca.profile('5678901','another')['days'])
        with self.assertRaises(ValueError):mca.link(dict(self.body,uid='5678902'))
        mca.link({'revoke':1})
        self.assertFalse(mca.profile('5678901','demo')['days'])

    def test_scope_and_trigger_options(self):
        mca.link(dict(self.body,first='2026-04-02',last='2026-04-03'))
        self.assertFalse(mca.prior('5678901','demo'))
        mca.link(self.body)
        h=mca.attach_prior(dict(found=True,past_sessions=5,recent_sessions=2,recent_window_days=30),'5678901','demo')
        cfg=dict(mp.DEFAULT,language='ja',concise_alerts=True,show_mca_activity=True)
        def lines(tm,**opts):
            return ' '.join(rt._line_set('returning',35,None,h,dict(cfg,**opts),{'time':tm},'join',1)[1])
        self.assertNotIn('2026/04/01',lines('2026-04-01T10:30:00+09:00'))
        self.assertIn('2026/04/01',lines('2026-04-01T11:05:00+09:00'))
        self.assertIn('通算5配信',lines('2026-05-01T12:00:00+09:00'))
        self.assertNotIn('2026/04/01',lines('2026-05-01T12:00:00+09:00',show_mca_activity=False))
        self.assertNotIn('通算',lines('2026-05-01T12:00:00+09:00',show_frequency=False))

    def test_hidden_history_warning_and_frequency_period(self):
        for lang,joined,period in [('ja','参加しました','直近30日'),('en','Joined','Last 30 days'),('zh','入场','近30天')]:
            cfg=dict(mp.DEFAULT,language=lang,concise_alerts=True,show_unknown_history=False,
                     show_category=True,show_first_event=True,show_previous_time=True)
            tags,lines=rt._line_set('unavailable',None,None,{},cfg,{},'join',1)
            self.assertEqual(tags,[joined])
            self.assertFalse(lines)
            cfg.update(show_frequency=True,show_total_frequency=True,show_recent_frequency=False,
                       show_interaction_sessions=True)
            h=dict(found=True,past_sessions=5,recent_window_days=30,recent_sessions=2,recent_comment_sessions=1)
            _,lines=rt._line_set('returning',None,None,h,cfg,{},'join',1)
            self.assertIn(period,' '.join(lines))

    def test_mca_attendance_and_combined_audience(self):
        import audience_analytics as audience
        source=self.root/'collector.sqlite'
        uid=self.body['uid']
        with sqlite3.connect(source) as db:
            audience._tables(db)
            db.execute("UPDATE audience_snapshot_meta SET published_generation=1")
            db.execute("INSERT INTO audience_snapshot_users(generation,target,uid,handle,gift_value) VALUES(1,'@demo',?,'example',140247)",(uid,))
        with closing(mca.connect(self.path,True)) as db,db:
            db.execute("INSERT INTO account_hits VALUES('demo','example','hash',?,1)",(uid,))
            db.execute("INSERT INTO account_owners VALUES('example',?)",(uid,))
            db.execute("INSERT INTO bills VALUES('hash','users',4,'only_mca','nickname',NULL,NULL,850)")
            mca.publish_audience_totals(db)
        with patch.object(history,'_load_config',return_value={'db_path':str(source)}):
            ranked=audience.overview(target='@demo',order='mca_coins',group='gifters')
            self.assertEqual(ranked['total'],2)
            first,second=ranked['rows']
            self.assertEqual((first['handle'],first['uid'],first['gift_value'],first['mca_coins']),('only_mca',None,None,850))
            self.assertEqual((second['uid'],second['gift_value'],second['mca_coins'],second['mca_days']),(uid,140247,55,1))
            self.assertEqual(mca.prior(uid,'demo')['first_day'],'2026-04-01')
            self.assertEqual(mca.profile(uid,'demo')['account_days'],['2026-04-01'])
            self.assertFalse(mca.prior('9999999','demo','only_mca'))
            self.assertFalse(mca.prior('9999999','other','only_mca'))
            self.assertEqual(audience.overview(q='@only_mca')['total'],1)
        with patch.object(audience,'_reader',return_value=None):
            self.assertEqual(audience.overview(target='@demo')['total'],2)

    def test_distinct_users_across_sources(self):
        import audience_analytics as audience
        source=self.root/'collector.sqlite'
        with sqlite3.connect(source) as db:
            db.execute("CREATE TABLE observations(target,user_id)")
            db.executemany("INSERT INTO observations VALUES('@demo',?)",[('5678901',),('9876543',)])
        mca.link(self.body)
        def events(db,uid,allowed):
            for day in ('01','02'):
                yield ({'target':'@demo','event_time':f'2026-04-{day}T12:00:00+09:00'},None,None)
        with patch.object(audience,'_reader',side_effect=lambda:sqlite3.connect(source)),patch.object(audience,'_source_plan',return_value=({},'test')),patch.object(audience,'_row_iter',side_effect=events),patch.object(history,'_ACTIVITY',return_value=False):
            mca.build_activity_snapshot(self.path,'demo')
        periods={r['period']:r for r in mca.overview({'room':'demo'})['activity']['rows']}
        self.assertEqual(periods['2026-04-01'],dict(period='2026-04-01',users=2,collector=2,mca=1))
        self.assertEqual(periods['2026-04']['users'],2)
        mca.link({'revoke':1})
        self.assertNotIn('activity',mca.overview({'room':'demo'}))

    def test_same_room_overlapping_gift_intervals_stay_out_of_sums(self):
        with closing(mca.connect(self.path,True)) as db,db:
            db.execute("INSERT INTO reports SELECT 'second','different-id',room,start,end,day,month,mode,coins,eligible,status,reason FROM reports WHERE hash='hash'")
            for k in ('hash','second'):
                db.execute("INSERT OR REPLACE INTO published VALUES(?)",(k,))
                db.execute("INSERT INTO spans VALUES(?,'10:00','11:00')",(k,))
                db.execute("INSERT INTO gift_times VALUES(?,'10:30')",(k,))
            mca.check_overlaps(db)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM published").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM withheld").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reports").fetchone()[0],2)
