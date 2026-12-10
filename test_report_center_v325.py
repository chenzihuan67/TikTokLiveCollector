"""Offline regression tests for report center; uses no user or network data."""
import gzip, json, tempfile, unittest, sqlite3, threading
from pathlib import Path
from datetime import datetime, timezone
from openpyxl import load_workbook
from report_data import catalog, resolve_scope, build_snapshot, aggregate, ReportError, parse_time
from report_excel import save_report


def record(mid, uid='1', gid='1', qty=1, unit=10, time='2026-12-09T19:05:00+09:00', room='r1', nickname='Same', **extra):
    return dict(kind='gift',target='demo',room_id=room,msg_id=mid,create_time=time,captured_at=time,structured={'type':'gift','user':{'user_id':uid,'unique_id':'account'+uid,'nickname':nickname},'gift':{'gift_id':gid,'name_en':'Rose','name_ja':'バラ','quantity':qty,'diamond_count':unit}},**extra)

def archive(root,name,rows,*,target='demo',room='r1',kind='canonical',start='2026-12-09T19:00:00+09:00',end='2026-12-09T20:00:00+09:00'):
    sd=Path(root)/name;sd.mkdir(parents=True,exist_ok=True)
    (sd/'session_ai.json').write_text(json.dumps({'session':dict(target=target,collector_session_id=name,room_id=room,started_at=start,ended_at=end)}),encoding='utf8')
    with gzip.open(sd/f'events_{kind}.jsonl.gz','wt',encoding='utf8') as f:
        for r in rows:f.write(json.dumps(r,ensure_ascii=False)+'\n')
    return sd

class Report325(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
    def tearDown(self):self.tmp.cleanup()
    def snap(self,mode='single',names=None,start=None,end=None,**kwargs):
        sessions,warnings=catalog([self.root],**kwargs)
        keys=[s.key for s in sessions if names is None or s.sid in names]
        sc,ss=resolve_scope(dict(target='demo',mode=mode,selected=keys,start=start,end=end),sessions)
        return build_snapshot(sc,ss,warnings=warnings)
    def test_single_and_interval_end_exclusive(self):
        archive(self.root,'a',[record('1'),record('2',time='2026-12-09T19:10:00+09:00')]);self.assertEqual(self.snap().summary()['coins'],20)
        s=self.snap('time',['a'],'2026-12-09T19:05:00','2026-12-09T19:10:00');self.assertEqual(s.summary()['coins'],10)
    def test_cross_and_noncontiguous_multi_with_clip(self):
        for i in range(3):archive(self.root,chr(97+i),[record(str(i),time=f'2026-12-0{7+i}T19:05:00+09:00')],start=f'2026-12-0{7+i}T19:00:00+09:00',end=f'2026-12-0{7+i}T20:00:00+09:00')
        s=self.snap('cross',None,'2026-12-07T00:00','2026-12-10T00:00');self.assertEqual((s.summary()['coins'],s.summary()['senders']), (30,1))
        self.assertEqual(self.snap('multi',['a','c']).summary()['coins'],20)
        self.assertEqual(self.snap('multi',['a','c'],'2026-12-08T00:00','2026-12-10T00:00').summary()['coins'],10)
    def test_identity_dedup_conflict_and_price_changes(self):
        a=record('a');archive(self.root,'a',[a,record('b',uid='2'),record('x',gid='2')]);archive(self.root,'b',[a,record('b',uid='2',unit=999),record('c',unit=30,nickname='Changed')],kind='clean')
        s=self.snap('multi');self.assertEqual((s.summary()['coins'],s.summary()['senders'],s.summary()['gifts']), (60,2,2));self.assertEqual(s.quality['duplicates'],1);self.assertEqual(s.quality['conflicts'],1);self.assertEqual(aggregate(s)['gifts']['gid:1'].price,'10–30')
    def test_same_room_msg_across_archives_before_time_clipping(self):
        archive(self.root,'a',[record('a',time='2026-12-09T19:04:00+09:00')]);archive(self.root,'b',[record('a',time='2026-12-09T19:06:00+09:00')],kind='clean')
        self.assertEqual(self.snap('multi',None,'2026-12-09T19:05','2026-12-09T19:10').summary()['coins'],0)
    def test_prefer_canonical_and_exclude_children(self):
        sd=archive(self.root,'a',[record('1')]);archive(sd,'child',[record('2',unit=999)],kind='clean');
        with gzip.open(sd/'events_clean.jsonl.gz','wt') as f:f.write(json.dumps(record('3',unit=999))+'\n')
        self.assertEqual(self.snap().summary()['coins'],10)
    def test_unknown_zero_invalid_and_non_gift(self):
        r=record('1',uid='',gid='',unit=0);r['create_time']='bad';archive(self.root,'a',[r,record('2',qty=-1),dict(kind='comment'),record('3',uid='',gid='',unit=0)])
        s=self.snap();self.assertEqual((s.summary()['events'],s.summary()['senders'],s.summary()['coins']), (2,0,0));self.assertEqual(s.quality['invalid'],1);self.assertEqual(s.quality['missing_uid'],2);self.assertEqual(s.quality['time_fallback'],1)
        self.assertEqual(len(aggregate(s)['users']),2)
    def test_empty_and_multilingual_files(self):
        archive(self.root,'a',[]);s=self.snap()
        for lang in ('zh','ja','en'):
            f=save_report(s,lang,self.root/(lang+'.xlsx'));w=load_workbook(f);self.assertEqual(len(w.worksheets),10);self.assertEqual(w.worksheets[0]['A5'].value,0);w.close()
    def test_live_readonly_projection_and_freeze(self):
        sd=self.root/'active';sd.mkdir();db=sqlite3.connect(sd/'session.db');db.execute('PRAGMA journal_mode=WAL');db.execute('CREATE TABLE canonical_events(canonical_id TEXT,record_json TEXT,projection_eligible INT,kind TEXT)');db.executemany('INSERT INTO canonical_events VALUES(?,?,?,?)',[('c1',json.dumps(record('1')),1,'gift'),('c2',json.dumps(record('2',unit=999)),0,'gift')]);db.commit()
        s=self.snap(live_path=sd,live_target='demo');db.execute('INSERT INTO canonical_events VALUES(?,?,?,?)',('c3',json.dumps(record('3')),1,'gift'));db.commit();self.assertEqual(s.summary()['coins'],10);self.assertEqual(self.snap(live_path=sd,live_target='demo').summary()['coins'],20);db.close()
    def test_database_only_source(self):
        dbfile=self.root/'history.sqlite';db=sqlite3.connect(dbfile);db.executescript('CREATE TABLE source_files(id INTEGER,path TEXT,kind TEXT,active_revision INTEGER,mtime_ns INTEGER);CREATE TABLE observations(id INTEGER,revision_id INTEGER,line_no INTEGER,target TEXT,collector_session_id TEXT,room_id TEXT,event_kind TEXT,raw_line BLOB)');db.execute('INSERT INTO source_files VALUES(1,?,?,1,1)',(str(self.root/'missing'/'events_canonical.jsonl.gz'),'events_canonical.jsonl.gz'));db.execute('INSERT INTO observations VALUES(1,1,1,?,?,?,?,?)',('demo','missing','r1','gift',json.dumps(record('1')).encode()));db.commit();db.close()
        s=self.snap(history_db=dbfile);self.assertEqual(s.summary()['coins'],10);self.assertEqual(s.sources[0]['status'],'database')
    def test_101_senders_and_safe_literal_names(self):
        archive(self.root,'a',[record(str(i),uid=str(i+1),nickname='=1+1') for i in range(101)]);s=self.snap();w=load_workbook(save_report(s,'en',self.root/'report.xlsx'));q=w.worksheets[1];n=w.worksheets[9];self.assertTrue(n['K102'].value.startswith('101 | '));self.assertIn('FIND(',q['I4'].value);self.assertEqual(w.worksheets[2]['B5'].data_type,'s');self.assertFalse(q['B4'].protection.locked);self.assertTrue(q.protection.sheet);self.assertTrue(n.column_dimensions['J'].hidden);w.close()
    def test_multi_workbook_and_partition(self):
        archive(self.root,'a',[record('1',gid=str(i+1),uid=str(i+1))|{'msg_id':str(i+1)} for i in range(121)]);archive(self.root,'b',[record('b',room='r2')]);s=self.snap('multi');w=load_workbook(save_report(s,'en',self.root/'report.xlsx'));self.assertGreaterEqual(len(w.worksheets),13);self.assertEqual(w.worksheets[0]['A5'].value,1220);self.assertEqual(w['11 Session Breakdown'].max_row,6);w.close()
    def test_reject_invalid_range_and_foreign_key(self):
        archive(self.root,'a',[record('1')]);sessions,_=catalog([self.root]);
        with self.assertRaises(ReportError):resolve_scope(dict(target='other',mode='single',selected=[sessions[0].key]),sessions)
        with self.assertRaises(ReportError):resolve_scope(dict(target='demo',mode='cross',start='2026-12-10',end='2026-12-09'),sessions)
        self.assertIsNone(parse_time('9999-01-01'))
    def test_cancel_and_unavailable(self):
        sd=archive(self.root,'a',[record('1')]);sessions,_=catalog([self.root]);sc,ss=resolve_scope(dict(target='demo',mode='single',selected=[sessions[0].key]),sessions);c=threading.Event();c.set()
        with self.assertRaisesRegex(ReportError,'CANCELLED'):build_snapshot(sc,ss,c)
        (sd/'events_canonical.jsonl.gz').unlink()
        with self.assertRaisesRegex(ReportError,'NO_READABLE_SOURCES'):build_snapshot(sc,ss)

if __name__=='__main__':unittest.main()
