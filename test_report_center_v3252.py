"""Focused regression tests for the v3.25.2 report quality refinements."""
import tempfile, unittest,json
from pathlib import Path
from unittest.mock import patch
from datetime import datetime
from collections import Counter
import report_data as rd, report_excel as re, ui_preferences as prefs
from test_report_center_v325 import record,archive
from openpyxl import load_workbook
class Report3252(unittest.TestCase):
 def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
 def tearDown(self):self.tmp.cleanup()
 def snap(self,**kw):
  ss,w=rd.catalog([self.root]);sc,ss=rd.resolve_scope(dict(target='demo',mode='multi',selected=[x.key for x in ss],**kw),ss);return rd.build_snapshot(sc,ss,warnings=w)
 def test_room_day_session(self):
  archive(self.root,'a',[record('1')]);archive(self.root,'b',[record('2')]);s=self.snap();p=s.summary()['participation'];self.assertEqual([p[k]['repeat'] for k in ('room','day','session')],[0,0,1]);self.assertEqual(s.summary()['coins'],20)
  archive(self.root,'c',[record('3',room='r2',time='2026-12-10T19:05:00+09:00')],room='r2');p=self.snap().summary()['participation'];self.assertEqual([p[k]['repeat'] for k in ('room','day','session')],[1,1,1])
 def test_treasure_legacy_and_degraded(self):
  a=archive(self.root,'a',[record('1')]);(a/'v3_summary.json').write_text(json.dumps({'integrity':'degraded','recent_incidents':[{'code':'TREASURE_AMOUNT_MISSING:123','first_seen_at':'2026-12-09T19:05:00+09:00'}]}));s=self.snap();q=s.summary()['classified_quality'];self.assertEqual(q['sessions'],{'treasure_only_logged':1});self.assertEqual(q['integrity'],{'degraded':1});self.assertEqual(s.quality['incomplete_sources'],1)
  for lang in ('zh','ja','en'):
   w=load_workbook(re.save_report(s,lang,self.root/f'{lang}.xlsx'),data_only=True);notes=w.worksheets[9];values=[c.value for row in notes.iter_rows(max_col=2) for c in row];self.assertIn(re.translator(lang)('宝箱已知开发遗留限制') if hasattr(re,'translator') else ('宝箱已知开发遗留限制' if lang=='zh' else '宝箱機能の既知の開発上の制約' if lang=='ja' else 'Known treasure feature limitation'),values);self.assertFalse(any(isinstance(v,str) and 'TREASURE_AMOUNT_MISSING:' in v for v in values));w.close()
 def test_connection_category(self):
  source={'integrity':'incomplete','incident_ranges':[{'code':'TREASURE_AMOUNT_MISSING:123'},{'code':'DISCONNECT_123'}]};q=rd.quality_summary([source]);self.assertEqual(q['incidents'],{'treasure':1,'coverage':1});self.assertEqual(q['sessions'],{'gift_relevant':1})
 def test_matrix_limit(self):
  archive(self.root,'a',[record('1',uid='1',gid='1'),record('2',uid='2',gid='2')]);s=self.snap();p=self.root/'limited.xlsx'
  with patch.object(re,'MAX_PAIR_CELLS',7),self.assertRaisesRegex(rd.ReportError,'RESOURCE_LIMIT_MATRIX'):re.save_report(s,'zh',p)
  self.assertFalse(p.exists())
 def test_default_saved_override(self):
  archive(self.root,'a',[record('1')]);p=self.root/'config'/'display.json'
  with patch.object(prefs,'PATH',p):
   prefs.write_preferences(scale=115);prefs.set_timezone('UTC');self.assertEqual(prefs.read(),115);self.assertEqual(self.snap().scope.zone,'UTC');self.assertEqual(self.snap(timezone='Asia/Tokyo').scope.zone,'Asia/Tokyo');self.assertEqual(prefs.read_timezone(),'UTC')
 def test_matrix_index_and_room_compare(self):
  archive(self.root,'a',[record(str(i),gid=str(i)) for i in range(45)]);archive(self.root,'b',[record('b',room='r2')],room='r2');s=self.snap();w=load_workbook(re.save_report(s,'zh',self.root/'r.xlsx'),data_only=True);self.assertIn('14 矩阵索引',w.sheetnames);self.assertIn('13 直播间对比',w.sheetnames);self.assertEqual(sum(r[6] for r in list(w['13 直播间对比'].values)[4:] if isinstance(r[6],int)),460);w.close()
 def test_dst_cells(self):
  archive(self.root,'a',[record('1',time='2026-11-01T01:30:00-04:00'),record('2',time='2026-11-01T01:30:00-05:00')]);s=self.snap(timezone='America/New_York');w=load_workbook(re.save_report(s,'zh',self.root/'r.xlsx'),data_only=True);ws=w['09 送礼事件'];self.assertIn('UTC-4',ws['A5'].number_format);self.assertIn('UTC-5',ws['A6'].number_format);w.close()
if __name__=='__main__':unittest.main()
