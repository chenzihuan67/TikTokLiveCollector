import unittest
from contribution_floor import reconcile

class FloorTests(unittest.TestCase):
    def test_empty_day_inside_report(self):
        from contribution_floor import exclude_empty_days
        points = [('2026-04-02', 80), (None, 5)]
        reports = [('A', '2026-04-01', '2026-04-03', 50)]
        base = reconcile(points, [r[1:] for r in reports])
        days = {'A': {'2026-04-01', '2026-04-03'}}
        self.assertEqual(exclude_empty_days(points, reports, days, base), ((130,85,50,5),80))
        self.assertEqual(exclude_empty_days(points, reports, {}, base), (base,0))

    def test_credit_card(self):
        self.assertEqual(reconcile([('02',80000)],[('01','01',50000),('02','02',50000)]),(130000,80000,100000,50000))

    def test_shared_capacity_and_endpoints(self):
        self.assertEqual(reconcile([('01',8),('03',5),('05',8)],[('01','05',8),('01','01',5)])[0],21)
        self.assertEqual(reconcile([('02',90),('04',10)],[('01','03',40),('04','06',60)])[0],150)

    def test_undated_cannot_establish_separation(self):
        self.assertEqual(reconcile([(None,35),('01',40)],[(None,None,25),('02','03',50)])[0],90)
        self.assertEqual(reconcile([(None,70)],[(None,None,80)])[0],80)

    def test_report_and_ranking_share_proof(self):
        import json,sqlite3,tempfile
        from contextlib import closing
        from pathlib import Path
        from unittest.mock import patch
        import mca_history as m,history_database as h,audience_analytics as a
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);archive=root/'archive';archive.mkdir()
            event=dict(kind='gift',target='@demo',event_time='2026-02-01T19:01:00+09:00',
                       structured=dict(user=dict(user_id='1000000',unique_id='viewer'),gift=dict(quantity=1,diamond_count=80000)))
            (archive/'events_canonical.jsonl').write_text(json.dumps(event)+'\n')
            ledger=root/'ledger.sqlite';main=root/'history.sqlite'
            cfg=dict(db_path=str(main),archive_roots=[str(archive)],enabled=True)
            with patch.object(m,'location',return_value=ledger),patch.object(h,'_load_config',return_value=cfg),patch.object(h,'_ACTIVITY',return_value=False):
                h._STOP.clear()
                h.scan()
                with closing(m.connect(ledger,True)) as db,db:
                    for month in ('01','02'):
                        day='2026-'+month+'-01';lo=day+'T19:00:00';hi=day+'T19:30:00'
                        db.execute("INSERT INTO reports VALUES(?,?,'demo',?,?,?,?, 'm',50000,1,'OK','')",(month,month,lo,hi,day,day[:7]))
                        db.execute("INSERT INTO published VALUES(?)",(month,))
                        db.execute("INSERT INTO spans VALUES(?,?,?)",(month,lo,hi))
                        db.execute("INSERT INTO bills VALUES(?,'users',1,'viewer','viewer',NULL,NULL,50000)",(month,))
                # February observation does not prove ownership in January.
                m.refresh_accounts(ledger)
                self.assertEqual(m.profile('1000000','@demo')['proof']['floor'],80000)
                m.link(dict(room='demo',account='viewer',uid='1000000',first='2026-01-01',
                            last='2026-01-01',proof='verified synthetic January ownership'))
                m.refresh_accounts(ledger)
                proof=m.profile('1000000','@demo')['proof']
                self.assertEqual((proof['floor'],proof['possible_overlap']),(130000,50000))
                with sqlite3.connect(main) as db,closing(a._reader()) as r:
                    plan=json.dumps(sorted(a._source_plan(r)[0]))
                    a._tables(db)
                    db.execute("UPDATE audience_snapshot_meta SET published_generation=1")
                    db.execute("INSERT INTO audience_snapshot_plan VALUES(1,1,'test',?)",(plan,))
                    db.execute("INSERT INTO audience_snapshot_users(generation,target,uid,gift_value) VALUES(1,'@demo','1000000',80000)")
                self.assertEqual(a.overview()['rows'][0]['confirmed_floor'],130000)
                with sqlite3.connect(main) as db:
                    db.execute("UPDATE audience_snapshot_plan SET revisions='[]'")
                self.assertEqual(a.overview()['rows'][0]['confirmed_floor'],100000)
