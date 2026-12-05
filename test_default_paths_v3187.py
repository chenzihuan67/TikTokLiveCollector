"""Portable install path selection: explicit user values > existing legacy root > previous default."""
import json, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
try:
 import collector as c
except ModuleNotFoundError as e:
 if e.name != 'msvcrt':raise
 c=None  # Windows-only Collector launcher cannot import on Linux
import history_database as h

class PathDefaults(unittest.TestCase):
 @unittest.skipIf(c is None, "Collector requires Windows msvcrt")
 def test_portable_fallback_and_detect_existing(self):
  with tempfile.TemporaryDirectory() as td:
   p=Path(td);existing=p/'legacy_data';existing.mkdir()
   absent=p/'does_not_exist'
   self.assertEqual(c.default_data_root(existing),existing.resolve())
   self.assertEqual(c.default_data_root(absent),c.INTERNAL_DATA.resolve())
   self.assertFalse(absent.exists(),'default probe must not create a path')
 @unittest.skipIf(c is None, "Collector requires Windows msvcrt")
 def test_collector_default_no_override_and_stored_manual_path(self):
  with tempfile.TemporaryDirectory() as td:
   p=Path(td);existing=p/'legacy_data';existing.mkdir(); manual=p/'manual';manual.mkdir()
   with patch.object(c,'PREFERRED_DATA_ROOT',existing), patch.object(c,'SHARED_STORAGE_CONFIG',p/'shared.json'),patch.object(c,'LOCAL_STORAGE_CONFIG',p/'local.json'), patch.dict(c.os.environ,{'TLC_DATA_ROOT':''}):
    self.assertEqual(c.resolve_data_root(),existing.resolve())
    (p/'shared.json').write_text(json.dumps({'data_root':str(manual)}),'utf8')
    self.assertEqual(c.resolve_data_root(),manual.resolve())
    (p/'shared.json').write_text(json.dumps({'data_root':'__DEFAULT__'}),'utf8')
    self.assertEqual(c.resolve_data_root(),existing.resolve())
    existing.rmdir()
    self.assertEqual(c.resolve_data_root(),c.INTERNAL_DATA.resolve())
 def test_history_db_auto_detect_and_fallback(self):
  with tempfile.TemporaryDirectory() as td:
   p=Path(td);existing=p/'legacy';existing.mkdir();default_archive=p/'portable_source';default_archive.mkdir()
   with patch.object(h,'PREFERRED_DATA_ROOT',existing),patch.object(h,'CONFIG',p/'config.json'),patch.object(h,'_DEFAULT_ROOT',str(default_archive)),patch.object(h,'BASE',p):
    d=h._load_config()
    self.assertEqual(d['archive_roots'],[str(default_archive)])
    self.assertEqual(d['db_path'],str(existing/'history'/'collector_history.sqlite3'))
    # An explicit path, including an explicit empty source list, must survive upgrades.
    custom_db=p/'custom.sqlite3'
    h._save_config({**d,'db_path':str(custom_db),'archive_roots':[]})
    saved=h._load_config()
    self.assertEqual(saved['db_path'],str(custom_db));self.assertEqual(saved['archive_roots'],[])
    (p/'config.json').unlink();existing.rmdir()
    fallback=h._load_config()
    self.assertEqual(fallback['db_path'],h.DEFAULT_DB)
    self.assertEqual(fallback['archive_roots'],[str(default_archive)])
    self.assertFalse(existing.exists(),'probe must not create external storage')
 def test_history_default_scan_uses_legacy_when_no_collector_root(self):
  with tempfile.TemporaryDirectory() as td:
   p=Path(td);existing=p/'standard';existing.mkdir()
   with patch.object(h,'PREFERRED_DATA_ROOT',existing),patch.object(h,'CONFIG',p/'none.json'),patch.object(h,'_DEFAULT_ROOT',None):
    self.assertEqual(h._load_config()['archive_roots'],[str(existing)])

if __name__=='__main__':unittest.main()
