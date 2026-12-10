"""Regression tests for v3.25.1, synthetic inputs only."""
import json, sqlite3, zipfile, unittest, tempfile
from pathlib import Path
from unittest.mock import patch
from datetime import datetime
from openpyxl import load_workbook
import report_data as rd
from report_excel import save_report, trend_rows
from test_report_center_v325 import record, archive

class Report3251(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
    def tearDown(self):self.tmp.cleanup()
    def snap(self,mode='multi',start=None,end=None,zone='Asia/Tokyo',**kw):
        ss,w=rd.catalog([self.root],**kw);scope,ss=rd.resolve_scope(dict(target='demo',mode=mode,selected=[s.key for s in ss],start=start,end=end,timezone=zone),ss);return rd.build_snapshot(scope,ss,warnings=w)
    def test_timezone_and_daily(self):
        archive(self.root,'a',[record('1',time='2026-12-10T00:30:00+09:00'),record('2',time='2026-12-10T09:30:00+09:00')],start='2026-12-09T00:00:00+09:00',end='2026-12-11T00:00:00+09:00')
        s=self.snap();self.assertEqual(len(trend_rows(s,'day')),1);self.assertEqual(trend_rows(s,'day')[0][3],20)
        self.assertEqual(self.snap('cross','2026-12-10','2026-12-11','UTC').summary()['coins'],10)
        self.assertEqual(self.snap('cross','2026-12-10','2026-12-11').summary()['coins'],20)
        self.assertEqual(rd.human_range(s.events[0].when,s.events[-1].when),'2026/12/10 00:30–09:30')
    def test_dst_bounds(self):
        for x in ('2026-03-08T02:30','2026-11-01T01:30'):
            with self.assertRaisesRegex(rd.ReportError,'AMBIGUOUS_LOCAL_TIME'):rd.scope_time(x,'America/New_York')
        self.assertNotEqual(rd.scope_time('2026-11-01T01:30-04:00','America/New_York'),rd.scope_time('2026-11-01T01:30-05:00','America/New_York'))
        archive(self.root,'a',[record('1',time='2026-11-01T01:30-04:00'),record('2',time='2026-11-01T01:30-05:00')]);s=self.snap(zone='America/New_York');r=trend_rows(s,'hour');self.assertEqual(len(r),2);self.assertNotEqual(r[0][2],r[1][2]);self.assertEqual(trend_rows(s,'day')[0][3],20)
    def test_chain_and_independent(self):
        archive(self.root,'a',[record('m1',canonical_event_id='c1')]);archive(self.root,'b',[record('m1',canonical_event_id='c2'),record('m2',canonical_event_id='c2')]);s=self.snap();self.assertEqual(s.summary()['coins'],10);self.assertEqual(s.quality['duplicates'],2);self.assertEqual([sum(e.coins for e in v[0]) for v in s.independent.values()],[10,10])
    def test_range_limit_and_fallback(self):
        a=record('x',time='2026-12-09T19:04:00+09:00');a['create_time']='bad';archive(self.root,'a',[a]+[record(str(i),time='2026-12-09T19:03:00+09:00') for i in range(20)]);archive(self.root,'b',[record('x',time='2026-12-09T19:06:00+09:00')],kind='clean');
        with patch.object(rd,'MAX_EVENTS',2):self.assertEqual(self.snap('multi','2026-12-09T19:05','2026-12-09T19:10').summary()['coins'],10)
    def test_db_catalog_bounds(self):
        p=self.root/'history.sqlite';db=sqlite3.connect(p);db.executescript('CREATE TABLE source_files(id INTEGER,path TEXT,kind TEXT,active_revision INTEGER,mtime_ns INTEGER);CREATE TABLE observations(id INTEGER,revision_id INTEGER,line_no INTEGER,target TEXT,collector_session_id TEXT,room_id TEXT,event_kind TEXT,raw_line BLOB,event_time TEXT)');
        for i,t in enumerate(['2026-11-01T19:05:00+09:00','2026-12-09T19:05:00+09:00'],1):
            db.execute('INSERT INTO source_files VALUES(?,?,?, ?,1)',(i,str(self.root/str(i)/'events_canonical.jsonl.gz'),'events_canonical.jsonl.gz',i));db.execute('INSERT INTO observations VALUES(?,?,1,?,?,?,?,?,?)',(i,i,'demo',str(i),'r1','gift',json.dumps(record(str(i),time=t)).encode(),t))
        db.commit();db.close();s=self.snap('cross','2026-12-09','2026-12-10',history_db=p);self.assertEqual((len(s.sources),s.summary()['coins']),(1,10))
    def test_health_datetime_cache_matrix(self):
        sd=archive(self.root,'a',[record(str(i),gid=str(i)) for i in range(1,146)]);(sd/'v3_summary.json').write_text(json.dumps({'integrity':'incomplete','recent_incidents':[{'code':'disconnect','first_seen_at':1796810400,'recovered_at':1796810407}]}));s=self.snap();self.assertEqual(s.quality['incomplete_sources'],1);self.assertEqual(len(s.sources[0]['fingerprint']),64)
        out=save_report(s,'zh',self.root/'r.xlsx');w=load_workbook(out,data_only=True);self.assertEqual(w['02 粉丝查询']['A8'].value,1450);self.assertEqual(w['01 直播总览']['A5'].value,1450);self.assertEqual(len([x for x in w if x.title.startswith('07 ')]),4);self.assertIsInstance(w['09 送礼事件']['A5'].value,datetime);self.assertEqual(w['09 送礼事件']['A5'].number_format,'yyyy/mm/dd hh:mm:ss');w.close()
        with zipfile.ZipFile(out) as z:self.assertTrue(all(b'numCache' in z.read(n) for n in z.namelist() if n.startswith('xl/charts/chart') and n.endswith('.xml')))
    def test_name_rejection(self):
        self.assertFalse(rd.valid_ja('string}ポイント)'));self.assertTrue(rd.valid_ja('バラ'))
if __name__=='__main__':unittest.main()
