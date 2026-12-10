"""Report Center routes served by the existing localhost HTTP server.
One bounded, explicitly requested job per instance; no scheduler or permanent cache.
"""
from __future__ import annotations
from dataclasses import replace
from pathlib import Path
import hashlib, json, re, secrets, shutil, tempfile, threading, time, zipfile
from urllib.parse import quote
import history_database, report_data, report_ui, ui_preferences
from report_data import ReportError,check_cancel

LOCK=threading.RLock();CATALOG_LOCK=threading.Lock();JOB=None
TTL=300

class Job:
    def __init__(self,owner):
        self.owner=owner;self.id=secrets.token_hex(16);self.cancel=threading.Event();self.phase='reading';self.done=0;self.total=0;self.error='';self.snapshot=None;self.summary=None;self.directory=None;self.result=None;self.expire=None;self.downloads=0
    def public(self):
        return dict(job=self.id,phase=self.phase,done=self.done,total=self.total,error=self.error,summary=self.summary,download=self.result.name if self.result else '')
    def cleanup(self):
        if self.expire:self.expire.cancel();self.expire=None
        if self.directory:self.directory.cleanup();self.directory=None
        self.snapshot=None;self.result=None


def expire(j):
    global JOB
    with LOCK:
        if JOB is j and j.phase in ('ready','done','error','cancelled'):
            if j.downloads:arm(j);return
            j.cleanup();JOB=None


def arm(j):
    if j.expire:j.expire.cancel()
    j.expire=threading.Timer(TTL,expire,args=(j,));j.expire.daemon=True;j.expire.start()


def getjob(req):
    j=JOB
    if not j or j.id!=req.get('job') or j.owner!=req.get('client'):raise ReportError('STALE_JOB')
    return j


def roots(root):
    return list(dict.fromkeys([str(root),*history_database._load_config().get('archive_roots',[])]))


def discover(root,live, target,cancel=None):
    if not CATALOG_LOCK.acquire(blocking=False):raise ReportError('CATALOG_BUSY')
    try:return report_data.catalog(roots(root),live,target,cancel,history_database._dbpath(history_database._load_config()))
    finally:CATALOG_LOCK.release()


def read_job(j,req,root,live,target):
    try:
        sessions,warnings=discover(root,live,target,j.cancel);scope,selected=report_data.resolve_scope(req,sessions)
        def progress(phase,done,total):
            with LOCK:j.done=done;j.total=total
        snap=report_data.build_snapshot(scope,selected,j.cancel,progress,warnings)
        with LOCK:
            check_cancel(j.cancel);j.snapshot=snap;j.summary=snap.summary();j.phase='ready';arm(j)
    except Exception as exc:
        with LOCK:j.error='CANCELLED' if j.cancel.is_set() else str(exc);j.phase='cancelled' if j.cancel.is_set() else 'error';j.cleanup();arm(j)


def safe_filename(target,scope,lang):
    t=re.sub(r'[^A-Za-z0-9._-]+','_',target).strip('._')[:60] or 'target'
    tz=report_data.report_zone(scope.zone);bounds=(scope.start.astimezone(tz).strftime('%Y%m%d-%H%M%S')+'_'+scope.end.astimezone(tz).strftime('%Y%m%d-%H%M%S')) if scope.start else scope.mode
    token=hashlib.sha256(json.dumps(scope.public(),sort_keys=True).encode()).hexdigest()[:10]
    zone=re.sub(r'[^A-Za-z0-9_-]+','-',scope.zone)[:50];return f'TLC_{t}_{bounds}_{zone}_{token}_Gift_Report_V{report_data.VERSION}_{lang.upper()}.xlsx'


def export_job(j,langs,separate,names,version):
    try:
        # Lazy import: no Excel dependency work on collector startup.
        from report_excel import save_report
        snap=j.snapshot;check_cancel(j.cancel);j.directory=tempfile.TemporaryDirectory(prefix='tlc_report_');folder=Path(j.directory.name);files=[]
        scopes=[('combined',snap)]
        if separate and len(snap.sessions)>1:
            # Use the frozen, deduplicated records; do not reread sources.
            for index,s in enumerate(snap.sessions,1):
                info=next(x for x in snap.sources if x['key']==s.key)
                if info['result']=='unavailable':continue
                sc=replace(snap.scope,mode='time' if snap.scope.start else 'single',selected=(s.key,));ev,dq=snap.independent.get(s.key,([e for e in snap.events if e.session_key==s.key],{}));ev=sorted(ev,key=lambda e:(e.when,e.line));info=dict(info,events=len(ev),coins=sum(e.coins for e in ev),quantity=sum(e.qty for e in ev),senders=len({e.uid for e in ev if e.uid}),first=report_data.iso(ev[0].when) if ev else '',last=report_data.iso(ev[-1].when) if ev else '')
                from collections import Counter
                q=Counter(missing_uid=sum(not e.uid for e in ev),missing_gid=sum(not e.gid for e in ev),time_fallback=sum(not e.platform for e in ev),ja_missing_or_invalid=sum(not report_data.valid_ja(e.ja) for e in ev),invalid=info.get('invalid',0))
                q.update(dq);q['incomplete_sources']=int(info.get('integrity') in report_data.ISSUE_STATES);q['unverified_sources']=int(info.get('integrity') in ('unknown','live'));scopes.append((f'session_{index:03}',report_data.Snapshot(sc,[s],ev,q,[info],snap.frozen,['独立场次报告使用同一冻结数据在场内去重；各场合计可能重叠。'])) )
        if len(scopes)*len(langs)>100:raise ReportError('TOO_MANY_REPORT_FILES')
        with LOCK:j.total=len(scopes)*len(langs);j.done=0
        for label,s in scopes:
            check_cancel(j.cancel);a=report_data.aggregate(s,j.cancel)
            for lang in langs:
                path=folder/(label+'_'+safe_filename(s.scope.target,s.scope,lang));save_report(s,lang,path,names=names,agg=a,cancel=j.cancel,software_version=version);files.append(path)
                with LOCK:j.done+=1
        check_cancel(j.cancel)
        if len(files)>1:
            result=folder/'TLC_Gift_Reports.zip'
            with zipfile.ZipFile(result,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=3) as z:
                for f in files:check_cancel(j.cancel);z.write(f,f.name)
            for f in files:f.unlink()
        else:result=files[0]
        with LOCK:check_cancel(j.cancel);j.result=result;j.phase='done';j.snapshot=None;arm(j)
    except Exception as exc:
        with LOCK:j.error='CANCELLED' if j.cancel.is_set() else str(exc);j.phase='cancelled' if j.cancel.is_set() else 'error';j.cleanup();arm(j)


def get(handler,path,qs,token):
    if path!='/reports':return False
    raw=ui_preferences.decorate(report_ui.render(token)).encode('utf-8')
    handler.send_response(200);handler.send_header('Content-Type','text/html; charset=utf-8');handler.send_header('Content-Length',str(len(raw)));handler.send_header('Cache-Control','no-store');handler.end_headers();handler.wfile.write(raw);return True


def post(handler,path,root,live,target,token,names,version):
    global JOB
    if not path.startswith('/api/reports/'):return False
    if handler.headers.get('X-TLC-Control-Token')!=token:handler.send_json({'error':'INVALID_TOKEN'},403);return True
    try:
        if not 0<int(handler.headers.get('Content-Length','0'))<=1_000_000:raise ReportError('INVALID_REQUEST_SIZE')
        req=handler.body_json()
        if not isinstance(req,dict):raise ReportError('INVALID_REQUEST')
        client=req.get('client','')
        if not isinstance(client,str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,100}',client):raise ReportError('INVALID_CLIENT')
        op=path.rsplit('/',1)[-1]
        if op=='catalog':
            sessions,warnings=discover(root,live,target);handler.send_json(dict(sessions=[s.public() for s in sessions],warnings=warnings,default_target=report_data.target_key(target),default_timezone=report_data.default_zone(),timezones=sorted(report_data.available_timezones())));return True
        if op=='default_timezone':
            if not isinstance(req.get('timezone'),str) or not req['timezone']:raise ReportError('INVALID_TIMEZONE')
            zone=report_data.report_zone(req['timezone']).key
            handler.send_json({'default_timezone':ui_preferences.set_timezone(zone)});return True
        if op=='download':
            with LOCK:
                j=getjob(req)
                if j.phase!='done' or not j.result or not j.result.is_file():raise ReportError('REPORT_NOT_READY')
                f=j.result;stream=f.open('rb');size=f.stat().st_size;j.downloads+=1
            try:
                handler.send_response(200);handler.send_header('Content-Type','application/zip' if f.suffix=='.zip' else 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');handler.send_header('Content-Disposition',f'attachment; filename="{f.name}"');handler.send_header('Content-Length',str(size));handler.send_header('Cache-Control','no-store');handler.end_headers()
                shutil.copyfileobj(stream,handler.wfile,1024*256)
            finally:
                stream.close()
                with LOCK:
                    j.downloads-=1
                    if JOB is j:arm(j)
            return True
        with LOCK:
            if op=='preview':
                if JOB:
                    if JOB.phase in ('reading','generating') or JOB.downloads:raise ReportError('REPORT_JOB_BUSY')
                    if JOB.owner!=client and JOB.phase in ('ready','done'):raise ReportError('REPORT_JOB_BUSY')
                    JOB.cleanup()
                JOB=Job(client);j=JOB;threading.Thread(target=read_job,args=(j,req,root,live,target),daemon=True).start();handler.send_json(j.public())
            elif op=='status':
                j=getjob(req);handler.send_json(j.public())
            elif op=='cancel':
                j=getjob(req)
                if j.downloads:raise ReportError('REPORT_JOB_BUSY')
                j.cancel.set()
                if j.phase not in ('reading','generating'):j.cleanup();JOB=None
                handler.send_json({'ok':True})
            elif op=='generate':
                j=getjob(req)
                if j.phase!='ready' or not j.snapshot:raise ReportError('PREVIEW_REQUIRED')
                lang=req.get('lang');langs=['zh','ja','en'] if lang=='all' else [lang]
                if any(x not in ('zh','ja','en') for x in langs):raise ReportError('INVALID_LANGUAGE')
                gift_names=names()
                if j.expire:j.expire.cancel();j.expire=None
                j.phase='generating';threading.Thread(target=export_job,args=(j,langs,req.get('separate') is True,gift_names,version),daemon=True).start();handler.send_json(j.public())
            else:handler.send_json({'error':'NOT_FOUND'},404)
    except (BrokenPipeError,ConnectionResetError):pass
    except Exception as exc:handler.send_json({'error':str(exc)},400)
    return True
