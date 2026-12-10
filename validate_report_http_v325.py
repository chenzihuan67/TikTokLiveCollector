import tempfile, threading, time, json, zipfile, urllib.request, urllib.error, io, sys, types
from pathlib import Path
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from openpyxl import load_workbook
core=types.ModuleType('collector');core.VERSION='3.25.2';core.DATA=Path(tempfile.gettempdir())/'tlc-report-test';sys.modules['collector']=core
import gui, report_routes, history_database
from test_report_center_v325 import archive, record
with tempfile.TemporaryDirectory() as td:
 root=Path(td);archive(root,'a',[record('1'),record('2',time='2026-12-09T19:10:00+09:00')]);archive(root,'b',[record('3',room='r2')],room='r2');
 with patch.object(gui,'DATA_ROOT',root),patch.object(history_database,'_load_config',return_value={'archive_roots':[],'db_path':str(root/'no.db')}):
  server=ThreadingHTTPServer(('127.0.0.1',0),gui.Handler);threading.Thread(target=server.serve_forever,daemon=True).start();base=f'http://127.0.0.1:{server.server_port}'
  def call(op,body={},token=gui.CONTROL_TOKEN,client='testclient1',raw=False):
   req=urllib.request.Request(base+'/api/reports/'+op,data=json.dumps({'client':client,**body}).encode(),headers={'Content-Type':'application/json','X-TLC-Control-Token':token})
   with urllib.request.urlopen(req,timeout=10) as r:
    b=r.read();return b if raw else json.loads(b)
  def wait(j,phase):
   for i in range(200):
    s=call('status',{'job':j})
    if s['phase']==phase:return s
    if s['phase'] in ('error','cancelled'):raise AssertionError(s)
    time.sleep(.05)
   raise AssertionError('timeout')
  try:
   html=urllib.request.urlopen(base+'/reports?lang=en').read().decode();assert 'Report Center' in html and 'レポートセンター' in html and '报告中心' in html
   try:call('catalog',token='');raise AssertionError('no token accepted')
   except urllib.error.HTTPError as e:assert e.code==403
   cats=call('catalog')['sessions'];assert len(cats)==2
   j=call('preview',{'target':'demo','mode':'multi','selected':[x['key'] for x in cats]})['job'];s=wait(j,'ready');assert s['summary']['coins']==30
   try:call('status',{'job':j},client='otherclient1');raise AssertionError('other client accepted')
   except urllib.error.HTTPError as e:assert e.code==400
   archive(root,'a',[record('new',unit=999)])
   call('generate',{'job':j,'lang':'all','separate':True});wait(j,'done');out=call('download',{'job':j},raw=True)
   with zipfile.ZipFile(io.BytesIO(out)) as z:
    assert len(z.namelist())==9
    for f in z.namelist():
     w=load_workbook(io.BytesIO(z.read(f)));assert w.worksheets[0]['A5'].value==(30 if f.startswith('combined') else next(x['coins'] for x in s['summary']['sources'] if x['key']==s['summary']['scope']['selected'][int(f.split('_')[1])-1])),(f,w.worksheets[0]['A5'].value);w.close()
   call('cancel',{'job':j});assert report_routes.JOB is None
   print('HTTP PASS: production GUI Handler with Windows collector stub; HTML three-language dictionary, token and owner isolation, multi-selection, freeze, 9 real XLSX, ZIP download, release')
  finally:server.shutdown();server.server_close()
