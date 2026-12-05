import unittest,sqlite3,tempfile,json,gzip
from pathlib import Path
from unittest.mock import patch
from datetime import datetime,timezone,timedelta
import history_database as h
class MemberProfileTest(unittest.TestCase):
 def test_aggregate_and_current_session_exclusion(self):
  with tempfile.TemporaryDirectory() as td:
   p=Path(td); dbpath=p/'temp.sqlite3'
   cfg={'db_path':str(dbpath)}
   db=h._connect(cfg)
   now=datetime.now(timezone.utc)
   def source(name,room,kind,days,level,ev):
    with db:
     f=db.execute('INSERT INTO source_files(path,kind) VALUES(?,?)',(str(p/name), 'events_clean.jsonl.gz'))
     fid=f.lastrowid
     rid=db.execute('INSERT INTO revisions(file_id,size_bytes,mtime_ns,started_at,status) VALUES(?,0,0,?,\'complete\')',(fid,now.isoformat())).lastrowid
     db.execute('UPDATE source_files SET active_revision=? WHERE id=?',(rid,fid))
     dt=(now-timedelta(days=days)).isoformat()
     db.execute('''INSERT INTO observations(revision_id,line_no,row_sha256,event_time,captured_at,room_id,collector_session_id,target,user_id,nickname,user_level,fan_level,event_kind,msg_id,content,parse_state,raw_line) VALUES(?,1,'x',?,?,?,?,?,?,?, ?,NULL,?,NULL,?,'parsed',?)''',(rid,dt,dt,room,'ss'+room,'@x','123','Alice',level,ev,'hello' if ev=='comment' else None,b'{}'))
   source('a','old1','comment',18,30,'comment')
   source('b','old2','gift',3,31,'gift')
   source('c','current','join',0,33,'join')
   db.close()
   with patch.object(h,'_load_config',return_value=cfg):
    d=h.member_visit_profile('123','@x','current','sscurrent',30)
   self.assertTrue(d['found'])
   self.assertEqual(d['past_sessions'],2,d)
   self.assertEqual(d['recent_sessions'],2,d)
   self.assertEqual(d['recent_user_level'],31,d)
   self.assertEqual(d['last_visit']['room_id'],'old2',d)
   self.assertGreaterEqual(d['days_since'],2.9)
   self.assertIn(d['coverage'],['unverified'])
if __name__=='__main__':unittest.main()
