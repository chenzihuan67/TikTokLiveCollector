"""Regression tests for actual field failure modes; no network required."""
import ast,asyncio,json,os,sys,tempfile,time,types,unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from collector_shadow import _atomic_json
from v3_merge import CanonicalMerger
from v3_pipeline import V3Pipeline

class Regression(unittest.TestCase):
 def test_direct_worker_reconnects_after_normal_return(self):
  from collector_direct import DirectWorker
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);stop=root/'stop';manifest=root/'manifest.json'
   class EventType:
    envelope='envelope'
   class FakeClient:
    instances=0
    def __init__(self,username):self.username=username;self.handlers={};FakeClient.instances+=1;self.instance=FakeClient.instances
    def on(self,event):
     def register(fn):self.handlers[event]=fn;return fn
     return register
    async def connect(self):
     if self.instance==1:return None
     await asyncio.sleep(.05);stop.touch();await asyncio.sleep(.30)
    async def disconnect(self):return None
   fake=types.ModuleType('piratetok_live');fake.TikTokLiveClient=FakeClient;fake.EventType=EventType
   args=SimpleNamespace(target='@selftest',data_root=str(root/'data'),stop_file=str(stop),manifest_file=str(manifest),room_id='123')
   with patch.dict(sys.modules,{'piratetok_live':fake}),patch.dict(os.environ,{'TLC_PIRATETOK_SITE':'','TLC_PIRATETOK_COOKIES':''},clear=False):
    asyncio.run(DirectWorker(args).run())
   status=json.loads(manifest.read_text(encoding='utf-8'))
   self.assertGreaterEqual(FakeClient.instances,2)
   self.assertGreaterEqual(status['reconnect_count'],1)
   self.assertEqual(status['connection_state'],'stopped')
 def test_manifest_sharing_violation(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'状態.json'
   with patch('collector_shadow.os.replace',side_effect=PermissionError(13,'sharing violation')):
    self.assertFalse(_atomic_json(p,{'state':'running'}))
   self.assertTrue(_atomic_json(p,{'state':'running'}));self.assertEqual(json.loads(p.read_text())['state'],'running')
 def test_dead_worker_overrides_connected_manifest(self):
  tree=ast.parse(Path(__file__).with_name('gui.py').read_text())
  fn=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name=='_shadow_snapshot')
  ns={'Path':Path,'json':json,'time':time,'read_status':__import__('worker_status').read_status};exec(compile(ast.Module(body=[fn],type_ignores=[]),'snapshot','exec'),ns)
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'status.json';p.write_text(json.dumps({'pid':1,'state':'running','connection_state':'connected'}))
   obj=SimpleNamespace(shadow_proc=SimpleNamespace(pid=1,returncode=2,poll=lambda:2),shadow_enabled_for_session=True,shadow_manifest_file=p,v3_pipeline=None)
   self.assertEqual(ns['_shadow_snapshot'](obj)['connection_state'],'error')
 def test_watchdog_restarts_dead_anonymous(self):
  tree=ast.parse(Path(__file__).with_name('gui.py').read_text())
  fn=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name=='_recover_worker')
  logs=[];starts=[]
  ns={'time':time,'connection_log':SimpleNamespace(record=lambda *a,**k:logs.append(a))}
  exec(compile(ast.Module(body=[fn],type_ignores=[]),'watchdog','exec'),ns)
  obj=SimpleNamespace(shadow_proc=SimpleNamespace(poll=lambda:2),v3_health_stop=SimpleNamespace(is_set=lambda:False),_worker_recovery_clocks={'anonymous':time.time()-100},shadow_log_handle=None,_start_shadow=lambda *a:starts.append(a))
  collector=SimpleNamespace(stop_requested=False,session_dir='session',target='@test')
  ns['_recover_worker'](obj,'anonymous',{},collector)
  self.assertEqual(len(starts),1);self.assertTrue(logs)
  ns['_recover_worker'](obj,'anonymous',{},collector)
  self.assertEqual(len(starts),1) # cooldown
  collector.stop_requested=True;obj._worker_recovery_clocks['anonymous']=0
  ns['_recover_worker'](obj,'anonymous',{},collector)
  self.assertEqual(len(starts),1) # manual stop wins
 def test_cached_status_and_pid_isolation(self):
  from worker_status import read_status
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'worker.json';p.write_text(json.dumps({'pid':123,'last_heartbeat_at_unix':42,'state':'running'}))
   self.assertEqual(read_status(p,123)['last_heartbeat_at_unix'],42)
   with patch('worker_status.Path.read_text',side_effect=PermissionError()):
    self.assertEqual(read_status(p,123)['last_heartbeat_at_unix'],42)
    self.assertNotIn('last_heartbeat_at_unix',read_status(p,456))
 def test_live_worker_single_missing_read_no_restart(self):
  tree=ast.parse(Path(__file__).with_name('gui.py').read_text())
  fn=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name=='_recover_worker')
  starts=[];ns={'time':time,'connection_log':SimpleNamespace(record=lambda *a,**k:None)}
  exec(compile(ast.Module(body=[fn],type_ignores=[]),'watchdog','exec'),ns)
  obj=SimpleNamespace(shadow_proc=SimpleNamespace(pid=123,poll=lambda:None),v3_health_stop=SimpleNamespace(is_set=lambda:False),_worker_recovery_clocks={'anonymous':time.time()-4000},shadow_log_handle=None,_start_shadow=lambda *a:starts.append(a))
  ns['_recover_worker'](obj,'anonymous',{},SimpleNamespace(stop_requested=False,session_dir='s',target='@x'))
  self.assertEqual(starts,[])
 def test_session_counters_do_not_reset_or_double_count(self):
  from worker_status import session_counters
  with tempfile.TemporaryDirectory() as session:
   for _ in range(3):
    s=session_counters(session,'node',{'pid':1,'amount_count':1})
    self.assertEqual(s['amount_count'],1)
   s=session_counters(session,'node',{'pid':2,'amount_count':0})
   self.assertEqual(s['amount_count'],1)
 def test_conflict_across_lifecycles(self):
  m=CanonicalMerger(preferred_source='anonymous')
  def rec(n,source,life):return {'kind':'treasure_box','room_id':'9007199254740993123','source':source,'sources':[source],'structured':{'envelope':{'envelope_id':'8100000000000000002','diamond_count':n,'amount_source':source,'lifecycle':life}}}
  m.update_entity(rec(600,'direct','create'))
  _,s=m.update_entity(rec(1000,'anonymous','result'))
  self.assertTrue(s['amount_conflict']);self.assertIsNone(s['amount_coins']);self.assertFalse(s['amount_known'])
 def test_restart_preserves_unread_old_tail(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);a=root/'a';b=root/'b';a.mkdir();b.mkdir()
   for p,mid in [(a,'1'),(b,'2')]:
    (p/'events_clean.jsonl').write_text(json.dumps({'source':'anonymous','kind':'comment','msg_id':mid,'room_id':'R','structured':{'message':mid}})+'\n')
   pipe=V3Pipeline(root/'out','anonymous',['anonymous'])
   pipe.register_source('anonymous',a);pipe.register_source('anonymous',b);pipe._drain_all(force=True)
   self.assertEqual(sum(t.lines for t in list(pipe.sources.values())+pipe._retired_tails),2)
   pipe.stop(wait=False)

if __name__=='__main__':unittest.main()
