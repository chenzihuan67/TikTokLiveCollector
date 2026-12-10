"""On-demand report snapshot. No changes to collectors or archives.
A snapshot owns immutable normalized rows and provenance; callers must release it.
"""
from __future__ import annotations
from collections import defaultdict, Counter
from dataclasses import dataclass, field, asdict, replace
from datetime import datetime, timezone, timedelta
from pathlib import Path
from contextlib import closing
import gzip, hashlib, json, math, re, sqlite3, threading, time
import history_data
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

JST = timezone(timedelta(hours=9)); UTC = timezone.utc
VERSION = '3.5.2'
DEFAULT_ZONE = 'Asia/Tokyo'  # Backward compatible when no preference exists.

def default_zone():
    from ui_preferences import read_timezone
    return read_timezone()

ISSUE_STATES={'incomplete','degraded'}

def incident_code(incident):
    code=text(incident.get('code')).split(':',1)[0].upper()
    return 'DISCONNECT' if re.fullmatch(r'DISCONNECT(?:_\d+)?',code) else code

def incident_category(incident):
    code=incident_code(incident); component=text(incident.get('component')).lower()
    if code.startswith('TREASURE_') or component=='treasure':return 'treasure'
    if code in ('DISCONNECT','SOURCE_NOT_HEALTHY') or component in ('connection','transport'):return 'coverage'
    if component=='gift' or code.startswith('GIFT_'):return 'gift'
    if component in ('storage','pipeline','projection','accounting'):return 'pipeline'
    return 'other'

def quality_summary(sources):
    counts=Counter();states=Counter();sessions=Counter()
    for src in sources:
        states[src.get('integrity','unknown')]+=1
        categories={incident_category(inc) for inc in src.get('incident_ranges',[])}
        for inc in src.get('incident_ranges',[]):counts[incident_category(inc)]+=1
        if categories & {'coverage','gift','pipeline'}:sessions['gift_relevant']+=1
        if categories=={'treasure'}:sessions['treasure_only_logged']+=1
        if 'other' in categories or (not categories and src.get('integrity') in ISSUE_STATES):sessions['unclassified']+=1
    return dict(incidents=dict(counts),integrity=dict(states),sessions=dict(sessions))

def participation(events,zone):
    groups={k:defaultdict(set) for k in ('room','day','session')};tz=report_zone(zone)
    for e in events:
        if not e.uid:continue
        if e.room:groups['room'][e.uid].add(e.room)
        groups['day'][e.uid].add(e.when.astimezone(tz).date());groups['session'][e.uid].add(e.session_key)
    return {k:dict(repeat=sum(len(v)>1 for v in group.values()),eligible=len(group)) for k,group in groups.items()}


def report_zone(name=DEFAULT_ZONE):
    try: return ZoneInfo(name or DEFAULT_ZONE)
    except (ZoneInfoNotFoundError, ValueError, TypeError): raise ReportError('INVALID_TIMEZONE')

def human_time(value, zone=DEFAULT_ZONE, seconds=True):
    dt=value if isinstance(value,datetime) else parse_time(value)
    return dt.astimezone(report_zone(zone)).strftime('%Y/%m/%d %H:%M:%S' if seconds else '%Y/%m/%d %H:%M') if dt else '—'

def offset_label(dt,zone):
    off=dt.astimezone(report_zone(zone)).utcoffset();minutes=int(off.total_seconds()//60);a=abs(minutes)
    return 'UTC'+('+' if minutes>=0 else '-')+str(a//60)+(f':{a%60:02d}' if a%60 else '')

def human_range(first,last,zone=DEFAULT_ZONE,seconds=False):
    a=first if isinstance(first,datetime) else parse_time(first)
    b=last if isinstance(last,datetime) else parse_time(last)
    if not a or not b:return ' ～ '.join(human_time(x,zone,seconds) for x in (a,b))
    a=a.astimezone(report_zone(zone));b=b.astimezone(report_zone(zone));fmt='%H:%M:%S' if seconds else '%H:%M'
    # Explicit offsets only where the two times have different offsets.
    if a.utcoffset()!=b.utcoffset():return human_time(a,zone,seconds)+' '+offset_label(a,zone)+' ～ '+human_time(b,zone,seconds)+' '+offset_label(b,zone)
    if a.date()==b.date():return a.strftime('%Y/%m/%d '+fmt)+'–'+b.strftime(fmt)
    return a.strftime('%Y/%m/%d '+fmt)+' ～ '+b.strftime(('%m/%d ' if a.year==b.year else '%Y/%m/%d ')+fmt)

def scope_time(value, zone):
    if not value: return None
    try:
        dt=datetime.fromisoformat(str(value).replace('Z','+00:00'))
    except (ValueError, TypeError): return parse_time(value)
    if dt.tzinfo is not None: return parse_time(value)
    tz=report_zone(zone)
    # Reject ambiguous/nonexistent wall times; explicit offsets remain accepted.
    a=dt.replace(tzinfo=tz,fold=0); b=dt.replace(tzinfo=tz,fold=1)
    if a.utcoffset()!=b.utcoffset(): raise ReportError('AMBIGUOUS_LOCAL_TIME')
    return parse_time(a.isoformat())

def display_iso(value,zone=DEFAULT_ZONE):
    return value.astimezone(report_zone(zone)).isoformat(timespec='milliseconds') if value else ''
# Explicit resource failure, never a partially truncated report. Matrices/long tables
# are split by the renderer. Bound the in-memory snapshot independently of Excel limits.
MAX_EVENTS = 250_000
MAX_PAIR_CELLS = 2_000_000

class ReportError(ValueError): pass

def check_cancel(cancel):
    if cancel is not None and cancel.is_set(): raise ReportError('CANCELLED')

def text(x): return '' if x is None else str(x)
def pick(d,*keys):
    return next((d[k] for k in keys if k in d and d[k] is not None and d[k] != ''),'')
def obj(x): return x if isinstance(x,dict) else {}
def target_key(v): return history_data.target_key(v)
def parse_time(x):
    if x is None or x=='': return None
    try:
        if isinstance(x,(int,float)) or re.fullmatch(r'\d+(?:\.\d+)?',str(x)):
            n=float(x); n=n/1000 if n>1e11 else n
            if not 946684800<=n<4102444800: return None
            return datetime.fromtimestamp(n,UTC)
        dt=datetime.fromisoformat(str(x).replace('Z','+00:00'))
        dt=(dt if dt.tzinfo else dt.replace(tzinfo=JST)).astimezone(UTC)
        return dt if 2000<=dt.year<2100 else None
    except (ValueError,TypeError,OverflowError,OSError): return None

def iso(x): return x.astimezone(JST).isoformat(timespec='milliseconds') if x else ''
def integer(x):
    if isinstance(x,bool) or not re.fullmatch(r'\d+',str(x)): return None
    n=int(x)
    return n if n<=10**12 else None

def valid_ja(x):
    s=text(x).strip()
    return bool(0<len(s)<=80 and re.search(r'[\u3040-\u30ff\u3400-\u9fff]',s) and not re.search(r'[{}]|\ufffd|ポイント[)）]|(?:string|user|gift)\s*\}',s,re.I))

@dataclass(frozen=True)
class Session:
    key:str; path:Path; target:str; sid:str; room:str; started:str; ended:str; status:str; archive:Path|None; database:Path|None=None; revisions:tuple[int,...]=()
    def public(self):
        return dict(key=self.key,target=self.target,sid=self.sid,room=self.room,started=self.started,ended=self.ended,status=self.status)


def catalog(roots, live_path=None, live_target='', cancel=None, history_db=None):
    """Configured roots only. Include incomplete archives as explicit unavailable rows.
    A live DB is allowed only for the current Collector-controlled path.
    """
    out={}; warnings=[]; live=Path(live_path).resolve() if live_path else None
    def add(sd, meta, active=False):
        sd=sd.resolve(); key=hashlib.sha256(str(sd).encode()).hexdigest()[:32]
        target=target_key(meta.get('target') or (live_target if active else ''))
        if not target: raise ReportError('Missing target')
        arc=history_data.completed_event_archive(sd)
        state=('canonical' if arc and 'canonical' in arc.name else 'clean-fallback' if arc else 'live' if active and (sd/'session.db').is_file() else 'unavailable')
        out[key]=Session(key,sd,target,text(meta.get('collector_session_id') or sd.name),text(meta.get('room_id')),iso(parse_time(meta.get('started_at'))),iso(parse_time(meta.get('ended_at'))),state,arc)
    for root in dict.fromkeys(Path(r).expanduser().resolve() for r in roots if r):
        check_cancel(cancel)
        if not root.is_dir(): warnings.append(f'{root}: unavailable root'); continue
        for p in root.rglob('session_ai.json'):
            check_cancel(cancel)
            if not p.resolve().is_relative_to(root): continue
            # Exclude child source archives where the parent session owns canonical data.
            if any((a/'session.db').is_file() or (a/'events_canonical.jsonl.gz').is_file() for a in p.parent.parents if a.is_relative_to(root)):
                continue
            try: add(p.parent,obj(json.loads(p.read_text(encoding='utf-8-sig')).get('session')),p.parent.resolve()==live)
            except (OSError,ValueError,TypeError,AttributeError) as e: warnings.append(f'{p.name}: {e}')
    if live and live.is_dir() and live_target and not any(s.path==live for s in out.values()):
        add(live,{},True)
    # Read-only fallback for previously imported sessions whose archive is absent.
    # Reuse the existing audience source-selection plan, never include raw layers.
    # DB-only metadata exposes conservative observed-event bounds, not official broadcast bounds.
    if history_db and Path(history_db).is_file():
        try:
            from audience_analytics import _source_plan
            dbpath=Path(history_db).resolve()
            with closing(sqlite3.connect(dbpath.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
                db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
                db.set_progress_handler(lambda:int(cancel is not None and cancel.is_set()),1000)
                accepted,_=_source_plan(db); groups={};cols={c[1] for c in db.execute('PRAGMA table_info(observations)')}
                for source in db.execute('SELECT path,active_revision FROM source_files WHERE active_revision IS NOT NULL'):
                    check_cancel(cancel);rev=source['active_revision']
                    if rev not in accepted:continue
                    folder=Path(source['path']).parent.resolve()
                    existing=next((x for x in out.values() if x.path==folder and x.status!='unavailable'),None)
                    if existing:continue
                    row=db.execute("SELECT target,collector_session_id,room_id FROM observations WHERE revision_id=? AND target IS NOT NULL AND target<>'' LIMIT 1",(rev,)).fetchone()
                    if not row:continue
                    target=target_key(row['target']);sid=text(row['collector_session_id'] or folder.name)
                    key=(str(folder),target,sid);g=groups.setdefault(key,{'revs':[],'room':text(row['room_id']),'start':None,'end':None});g['revs'].append(rev)
                    # DB-only coverage is observed-event bounds, not official broadcast bounds.
                    if 'event_time' in cols:
                        bounds=db.execute('SELECT MIN(julianday(event_time)),MAX(julianday(event_time)),SUM(julianday(event_time) IS NULL) FROM observations WHERE revision_id=?',(rev,)).fetchone()
                        if bounds[2]:g['unknown_bounds']=True
                        if bounds[0] is not None:
                            a,b=(datetime.fromtimestamp((v-2440587.5)*86400,UTC) for v in bounds[:2])
                            # Widen conservative observed bounds to avoid floating point exclusion.
                            a-=timedelta(seconds=1);b+=timedelta(seconds=1)
                            g['start']=min(g['start'],a) if g['start'] else a;g['end']=max(g['end'],b) if g['end'] else b
                for (folder,target,sid),g in groups.items():
                    if any(x.target==target and x.sid==sid and x.status!='unavailable' for x in out.values()):continue
                    for k in list(out):
                        if out[k].target==target and out[k].sid==sid and out[k].status=='unavailable':del out[k]
                    key=hashlib.sha256(('db:'+str(dbpath)+':'+folder+':'+sid).encode()).hexdigest()[:32]
                    out[key]=Session(key,Path(folder),target,sid,g['room'],iso(g['start']) if not g.get('unknown_bounds') else '',iso(g['end']) if not g.get('unknown_bounds') else '','database',None,dbpath,tuple(sorted(g['revs'])))
                db.rollback()
        except (OSError,sqlite3.Error,ValueError) as exc:
            check_cancel(cancel);warnings.append(f'History DB fallback: {exc}')
    return sorted(out.values(),key=lambda s:(s.started,s.sid,s.key),reverse=True),warnings

@dataclass(frozen=True)
class Scope:
    target:str; mode:str; selected:tuple[str,...]; start:datetime|None; end:datetime|None; zone:str=DEFAULT_ZONE
    def public(self):return dict(target=self.target,mode=self.mode,selected=list(self.selected),start=display_iso(self.start,self.zone),end=display_iso(self.end,self.zone),timezone=self.zone)

def resolve_scope(req,sessions):
    target=target_key(req.get('target')); mode=text(req.get('mode')); keys=req.get('selected',[])
    if not target or mode not in {'single','time','cross','multi'}:raise ReportError('INVALID_SCOPE')
    if not isinstance(keys,list) or any(not isinstance(k,str) for k in keys):raise ReportError('INVALID_SCOPE')
    keys=list(dict.fromkeys(keys)); zone=text(req.get('timezone') or default_zone());report_zone(zone);start=scope_time(req.get('start'),zone) if mode!='single' else None;end=scope_time(req.get('end'),zone) if mode!='single' else None
    if mode=='single':start=end=None
    elif mode in {'time','cross'} or req.get('start') or req.get('end'):
        if not start or not end or start>=end:raise ReportError('INVALID_TIME_RANGE')
    if mode=='cross':
        # Unknown metadata bounds cannot prove exclusion; include for inspection.
        selected=[s for s in sessions if s.target==target and (not parse_time(s.started) or parse_time(s.started)<end) and (not parse_time(s.ended) or parse_time(s.ended)>start)]
    else:
        if not keys or (mode in {'single','time'} and len(keys)!=1):raise ReportError('SELECT_SESSIONS')
        by={s.key:s for s in sessions if s.target==target}
        if any(k not in by for k in keys):raise ReportError('STALE_OR_FOREIGN_SESSION')
        selected=[by[k] for k in keys]
    if not selected:raise ReportError('NO_MATCHING_SESSIONS')
    # Prefer authoritative finalized copy then live, older CLEAN fallback last.
    selected.sort(key=lambda s:({'canonical':0,'live':1,'clean-fallback':2,'database':3,'unavailable':4}[s.status],s.started,s.key))
    return Scope(target,mode,tuple(s.key for s in selected),start,end,zone),selected

@dataclass(frozen=True)
class Event:
    when:datetime; captured:datetime|None; platform:datetime|None; raw_time:str; raw_capture:str
    session:str; session_key:str; room:str; msg:str; canonical:str; uid:str; handle:str; nickname:str
    gid:str; en:str; ja:str; unit:int; qty:int; source:str; line:int; raw_hash:str='' 
    @property
    def coins(self): return self.unit*self.qty
    @property
    def user_key(self): return 'uid:'+self.uid if self.uid else f'unknown:{self.session_key}:{self.line}'
    @property
    def gift_key(self): return 'gid:'+self.gid if self.gid else f'unknown:{self.session_key}:{self.line}'


def normalize(rec,s:Session,line,users=None,gifts=None):
    if not isinstance(rec,dict):raise ReportError('INVALID_RECORD')
    st=obj(rec.get('structured')) or rec; kind=text(pick(rec,'kind','k') or st.get('type')).lower()
    if kind!='gift':return None
    if rec.get('projection_eligible') is False:return None
    if target_key(rec.get('target') or s.target)!=s.target:raise ReportError('FOREIGN_TARGET')
    raw_time=text(pick(rec,'create_time','event_time')); raw_capture=text(pick(rec,'captured_at','time','timestamp'))
    u=obj(st.get('user')); g=obj(st.get('gift'))
    if 'k' in rec and 'structured' not in rec:
        # Existing legacy reference decoder; preserve both source names.
        old=history_data.normalize(rec,s.public(),users,gifts)
        up=obj((users or {}).get(text(rec.get('u')))); gp=obj((gifts or {}).get(text(rec.get('g'))))
        u={'user_id':up.get('id'),'unique_id':up.get('uid'),'nickname':up.get('n') or up.get('d')}
        g={'gift_id':gp.get('id') or rec.get('g'),'name_en':gp.get('en') or gp.get('n'),'name_ja':gp.get('ja'),'quantity':rec.get('q',1),'diamond_count':gp.get('v')}
        raw_capture=old['time']; raw_time=''
    platform=parse_time(raw_time); captured=parse_time(raw_capture); when=platform or captured
    qty=integer(pick(g,'quantity','repeat_count')); unit=integer(pick(g,'diamond_count','unit_value'))
    if not when:raise ReportError('MISSING_TIME')
    if qty is None or qty<=0 or unit is None:raise ReportError('INVALID_PRICE_OR_QUANTITY')
    if unit*qty>10**15:raise ReportError('UNSAFE_EXCEL_INTEGER')
    uid=text(pick(u,'user_id','id')); gid=text(pick(g,'gift_id','id'))
    if uid=='0':uid=''
    if gid=='0':gid=''
    return Event(when,captured,platform,raw_time,raw_capture,text(rec.get('collector_session_id') or s.sid),s.key,text(pick(rec,'room_id','room') or s.room),text(pick(rec,'msg_id','message_id') or st.get('source_msg_id')),text(rec.get('canonical_event_id')),uid,text(pick(u,'unique_id','display_id')),text(pick(u,'nickname','display_name')),gid,text(pick(g,'name_en','name','display_name')),text(g.get('name_ja')),unit,qty,s.status,line,hashlib.sha256(json.dumps(rec,sort_keys=True,ensure_ascii=True).encode()).hexdigest() if not rec.get('canonical_event_id') and not pick(rec,'msg_id','message_id') else '')


def source_records(s,cancel):
    """Read one authoritative source, under a read-only SQLite transaction for LIVE.
    Completed gzip must be unchanged throughout the read; no raw/child stream merge.
    """
    if s.status=='unavailable':raise ReportError('SOURCE_UNAVAILABLE')
    if s.status=='database':
        with closing(sqlite3.connect(s.database.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
            db.set_progress_handler(lambda:int(cancel is not None and cancel.is_set()),1000)
            try:
                for revision in s.revisions:
                    if not db.execute('SELECT 1 FROM source_files WHERE active_revision=?',(revision,)).fetchone():raise ReportError('SOURCE_CHANGED')
                    for rowid,raw in db.execute("SELECT id,raw_line FROM observations WHERE revision_id=? AND lower(event_kind)='gift' ORDER BY line_no",(revision,)):
                        check_cancel(cancel)
                        try:rec=json.loads(raw)
                        except (ValueError,UnicodeError):rec=None
                        yield rowid,rec,None,None
            finally:db.rollback()
        return
    if s.status=='live':
        dbpath=s.path/'session.db'
        with closing(sqlite3.connect(dbpath.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            db.execute('PRAGMA query_only=ON'); db.execute('BEGIN')
            db.set_progress_handler(lambda:int(cancel is not None and cancel.is_set()),1000)
            try:
                for line,cid,raw in db.execute("SELECT rowid,canonical_id,record_json FROM canonical_events WHERE projection_eligible=1 AND kind='gift' ORDER BY rowid"):
                    check_cancel(cancel); rec=json.loads(raw); rec.setdefault('canonical_event_id',cid); yield line,rec,None,None
            finally:db.rollback()
        return
    arc=s.archive
    if not arc or not arc.resolve().is_relative_to(s.path.resolve()) or history_data.completed_event_archive(s.path)!=arc:raise ReportError('SOURCE_CHANGED')
    before=arc.stat(); users=gifts=None
    # Legacy compact records need references. Load only when present.
    if (s.path/'users.jsonl').is_file():users=history_data.references(s.path,'users.jsonl','u',cancel)
    if (s.path/'gifts.jsonl').is_file():gifts=history_data.references(s.path,'gifts.jsonl','g',cancel)
    with gzip.open(arc,'rt',encoding='utf-8-sig') as f:
        for line,raw in enumerate(f,1):
            check_cancel(cancel)
            if not raw.strip():continue
            try:rec=json.loads(raw)
            except ValueError:rec=None
            yield line,rec,users,gifts
            if line%1000==0:time.sleep(.001)
    after=arc.stat()
    if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):raise ReportError('SOURCE_CHANGED')

@dataclass
class Snapshot:
    scope:Scope; sessions:list[Session]; events:list[Event]; quality:Counter; sources:list[dict]; frozen:str; warnings:list[str]=field(default_factory=list); independent:dict=field(default_factory=dict)
    def summary(self):
        e=self.events
        return dict(scope=self.scope.public(),frozen=self.frozen,events=len(e),session_count=len(self.sessions),observed_sessions=len({x.session_key for x in e}),observed_rooms=len({x.room for x in e if x.room}),senders=len({x.uid for x in e if x.uid}),gifts=len({x.gid for x in e if x.gid}),quantity=sum(x.qty for x in e),coins=sum(x.coins for x in e),quality=dict(self.quality),classified_quality=quality_summary(self.sources),participation=participation(e,self.scope.zone),sources=self.sources,warnings=self.warnings,first=display_iso(e[0].when,self.scope.zone) if e else '',last=display_iso(e[-1].when,self.scope.zone) if e else '')


def source_health(s):
    # Source-side health is separate from successful reading/accounting.
    if s.status=='database':return dict(integrity='unknown',incidents=None,incident_ranges=[],fingerprint='')
    out=dict(integrity='live' if s.status=='live' else 'unknown',incidents=None,incident_ranges=[],fingerprint='')
    try:
        health=json.loads((s.path/'v3_summary.json').read_text(encoding='utf-8-sig'))
        out['integrity']=text(health.get('integrity') or obj(health.get('health_dimensions')).get('integrity') or obj(health.get('health_dimensions')).get('completeness') or 'unknown').lower()
        if out['integrity'] not in ISSUE_STATES|{'full','complete','live','unknown'}:out['integrity']='unknown'
        inc={}
        for x in [*(health.get('recent_incidents') or []),*(health.get('active_incidents') or [])]:
            if not isinstance(x,dict):continue
            key=text(x.get('incident_id')) or (text(x.get('code')),text(x.get('source')),text(x.get('first_seen_at')))
            inc[key]=dict(code=text(x.get('code')),component=text(x.get('component')),source=text(x.get('source')),start=iso(parse_time(x.get('first_seen_at'))),end=iso(parse_time(x.get('recovered_at'))),active=bool(x.get('active')))
        out['incidents']=len(inc);out['incident_ranges']=list(inc.values())
        if s.status=='live' and out['integrity'] not in ISSUE_STATES:out['integrity']='live'
    except (OSError,ValueError,TypeError,AttributeError):pass
    return out

def event_keys(e,target):
    keys=[]
    if e.room and e.msg:keys.append(('msg',target,e.room,e.msg))
    if e.canonical:keys.append(('cid',target,e.room or e.session,e.canonical))
    if not keys and e.session and e.raw_hash:keys.append(('exact_copy',target,e.session,e.line,e.raw_hash))
    return keys

def deduplicate(candidates,target,cancel=None):
    quality=Counter()
    # Union aliases transitively. Source priority is catalog order; only in-scope
    # events and boundary-linked identities enter resolution. Contradictory accounting is flagged and
    # does not extend aliases (avoids conflating unrelated events via bad IDs).
    parent=list(range(len(candidates)));seen={}
    def root(i):
        while parent[i]!=i:parent[i]=parent[parent[i]];i=parent[i]
        return i
    def accounting(e):return(e.uid,e.gid,e.unit,e.qty)
    for i,e in enumerate(candidates):
        if i%1000==0:check_cancel(cancel)
        keys=event_keys(e,target);matches=sorted({root(seen[k]) for k in keys if k in seen})
        if matches:
            first=min(matches,key=lambda x:(candidates[x].platform is None,x));parent[i]=first
            if all(accounting(candidates[x])==accounting(e) for x in matches):
                quality['duplicates']+=len(matches)
                if any(candidates[x].when!=e.when for x in matches):quality['duplicate_time_conflicts']+=1
                # A real platform timestamp outranks a capture-time fallback.
                # Otherwise preserve canonical/source order for the same identity.
                winner=min([i,*matches],key=lambda x:(candidates[x].platform is None,x))
                parent[winner]=winner
                for x in [i,*matches]:parent[x]=winner
                for k in keys:seen[k]=winner
            else:quality['conflicts']+=1
        else:
            for k in keys:seen[k]=i
    events=[e for i,e in enumerate(candidates) if root(i)==i];return events,quality


def in_scope(e,scope):
    return not ((scope.start and e.when<scope.start) or (scope.end and e.when>=scope.end))

class BoundaryIndex:
    """Ephemeral, disk-backed identity-only index for clipped reports.
    Outside records do not count towards the output capacity or stay in memory.
    Only outside identities connected to an in-scope record are materialized.
    The unnamed SQLite database disappears when the connection closes.
    """
    def __init__(self,db):
        self.db=db;db.execute('PRAGMA cache_size=-8192');db.execute('PRAGMA temp_store=FILE')
        db.executescript('CREATE TABLE candidates(id INTEGER PRIMARY KEY, sid TEXT, payload TEXT); CREATE INDEX by_session ON candidates(sid); CREATE TABLE aliases(k TEXT, rid INTEGER); CREATE INDEX alias_key ON aliases(k); CREATE INDEX alias_row ON aliases(rid);')
    @staticmethod
    def key(k):return json.dumps(k,ensure_ascii=True,separators=(',',':'))
    def add(self,e,target):
        keys=event_keys(e,target)
        if not keys:return
        # Only fields needed to resolve identity/time/accounting; no source payload.
        data=[e.when.isoformat(),bool(e.platform),e.session,e.session_key,e.room,e.msg,e.canonical,e.uid,e.gid,e.unit,e.qty,e.source,e.line,e.raw_hash]
        rid=self.db.execute('INSERT INTO candidates(sid,payload) VALUES(?,?)',(e.session_key,json.dumps(data,ensure_ascii=True,separators=(',',':')))).lastrowid
        self.db.executemany('INSERT INTO aliases(k,rid) VALUES(?,?)',[(self.key(k),rid) for k in keys])
    def remove(self,sid):
        self.db.execute('DELETE FROM aliases WHERE rid IN (SELECT id FROM candidates WHERE sid=?)',(sid,));self.db.execute('DELETE FROM candidates WHERE sid=?',(sid,))
    def linked(self,rows,target,cancel=None):
        todo=list({self.key(k) for e in rows for k in event_keys(e,target)});checked=set();seen=set();out=[]
        while todo:
            check_cancel(cancel);k=todo.pop()
            if k in checked:continue
            checked.add(k)
            for rid,payload in self.db.execute('SELECT c.id,c.payload FROM aliases a JOIN candidates c ON c.id=a.rid WHERE a.k=?',(k,)):
                if rid in seen:continue
                seen.add(rid)
                if len(out)>=MAX_EVENTS:raise ReportError('RESOURCE_LIMIT_LINKED_IDENTITIES')
                when,platform,session,skey,room,msg,cid,uid,gid,unit,qty,source,line,rawhash=json.loads(payload);dt=parse_time(when)
                e=Event(dt,None,dt if platform else None,'','',session,skey,room,msg,cid,uid,'','',gid,'','',unit,qty,source,line,rawhash);out.append(e)
                todo.extend(self.key(alias) for alias in event_keys(e,target) if self.key(alias) not in checked)
        return out


def build_snapshot(scope,sessions,cancel=None,progress=lambda *a:None,warnings=None):
    if scope.start or scope.end:
        with closing(sqlite3.connect('')) as db:return _build_snapshot(scope,sessions,cancel,progress,warnings,BoundaryIndex(db))
    return _build_snapshot(scope,sessions,cancel,progress,warnings,None)

def _build_snapshot(scope,sessions,cancel,progress,warnings,boundary):
    candidates=[];quality=Counter();source_info=[];retained=[]
    for i,s in enumerate(sessions):
        check_cancel(cancel);progress('reading',i,len(sessions));local=[];q=Counter();health=source_health(s)
        digest=hashlib.sha256()
        try:
            for line,rec,users,gifts in source_records(s,cancel):
                try:e=normalize(rec,s,line,users,gifts)
                except (ValueError,TypeError,AttributeError,OverflowError):q['invalid']+=1;continue
                if e is None:continue
                if not in_scope(e,scope):
                    if boundary:boundary.add(e,scope.target)
                    continue
                if len(candidates)+len(local)>=MAX_EVENTS:raise ReportError('RESOURCE_LIMIT_EVENTS')
                local.append(e)
                digest.update(json.dumps(rec,ensure_ascii=True,sort_keys=True,separators=(',',':')).encode());digest.update(b'\n')
        except (OSError,EOFError,ValueError,sqlite3.Error) as exc:
            check_cancel(cancel)
            if 'RESOURCE_LIMIT' in str(exc):raise
            if boundary:boundary.remove(s.key)
            quality['unavailable_sources']+=1;source_info.append(dict(s.public(),**health,result='unavailable',error=str(exc),events=None,coins=None,quantity=None,senders=None));retained.append(s);continue
        # Unknown DB-only bounds require inspecting events; exclude proven empty
        # out-of-range candidates from cross-mode, not explicit user selections.
        if scope.mode=='cross' and s.status=='database' and not local and not q:
            if boundary:boundary.remove(s.key)
            continue
        health['fingerprint']=digest.hexdigest()
        quality.update(q);retained.append(s);candidates.extend(local)
        if health['integrity'] in ISSUE_STATES:quality['incomplete_sources']+=1
        elif health['integrity'] in ('unknown','live'):quality['unverified_sources']+=1
        source_info.append(dict(s.public(),**health,result='partial' if q or s.status in ('live','database') or health['integrity'] in ISSUE_STATES else 'read',events=0,coins=0,quantity=0,senders=0,invalid=q['invalid'],first='',last=''))
    if not source_info or all(s['result']=='unavailable' for s in source_info):raise ReportError('NO_READABLE_SOURCES')
    # Preserve a separate in-session view of the very same frozen inputs.
    # Separate output is not an arbitrary allocation of cross-session duplicates.
    independent={}; grouped=defaultdict(list)
    if boundary:
        linked=boundary.linked(candidates,scope.target,cancel)
        candidates.extend(linked);order={s.key:i for i,s in enumerate(sessions)}
        candidates.sort(key=lambda e:(order[e.session_key],e.line))
    for e in candidates:grouped[e.session_key].append(e)
    for info in source_info:
        if info['result']=='unavailable':continue
        rows,q=deduplicate(grouped.pop(info['key'],[]),scope.target,cancel)
        in_rows=[e for e in rows if in_scope(e,scope)];q['outside_authoritative']=len(rows)-len(in_rows);independent[info['key']]=(in_rows,q)
    resolved,q=deduplicate(candidates,scope.target,cancel);events=[e for e in resolved if in_scope(e,scope)];q['outside_authoritative']=len(resolved)-len(events);quality.update(q);del candidates,grouped,resolved
    by=defaultdict(list)
    for e in events:
        by[e.session_key].append(e)
        if not e.canonical and not (e.room and e.msg):quality['unverified_identity']+=1
        if not e.uid:quality['missing_uid']+=1
        if not e.gid:quality['missing_gid']+=1
        if not e.platform:quality['time_fallback']+=1
        if not valid_ja(e.ja):quality['ja_missing_or_invalid']+=1
    for info in source_info:
        if info['result']=='unavailable':continue
        rows=by[info['key']]
        info.update(events=len(rows),coins=sum(x.coins for x in rows),quantity=sum(x.qty for x in rows),senders=len({x.uid for x in rows if x.uid}),first=iso(min((x.when for x in rows),default=None)),last=iso(max((x.when for x in rows),default=None)))
        if info['status']=='live' and not info['started']:info['started']=info['first']
        rooms=sorted({x.room for x in rows if x.room});info['room_ids']=rooms or ([info['room']] if info['room'] else [])
        if not info['room'] and len(rooms)==1:info['room']=rooms[0]
    events.sort(key=lambda e:(e.when,e.session_key,e.line));progress('ready',len(sessions),len(sessions))
    if sum(e.coins for e in events)>10**15 or sum(e.qty for e in events)>10**15:raise ReportError('UNSAFE_EXCEL_INTEGER')
    return Snapshot(replace(scope,selected=tuple(s.key for s in retained)),retained,events,quality,source_info,display_iso(datetime.now(UTC),scope.zone),list(warnings or []),independent)

@dataclass
class Bucket:
    qty:int=0; coins:int=0; count:int=0; prices:set=field(default_factory=set); first:datetime|None=None; last:datetime|None=None; bins:set=field(default_factory=set); latest:Event|None=None
    def add(self,e):
        self.qty+=e.qty;self.coins+=e.coins;self.count+=1;self.prices.add(e.unit);self.first=min(self.first,e.when) if self.first else e.when;self.last=max(self.last,e.when) if self.last else e.when;self.bins.add(int(e.when.timestamp())//300);self.latest=e
    @property
    def price(self):return next(iter(self.prices)) if len(self.prices)==1 else f'{min(self.prices)}–{max(self.prices)}' if self.prices else None

def aggregate(snapshot,cancel=None):
    users=defaultdict(Bucket);gifts=defaultdict(Bucket);pairs=defaultdict(Bucket); times=defaultdict(lambda:[0,0,0]); price_groups=[[0,0] for _ in range(4)]; ja={}; en={}
    for i,e in enumerate(snapshot.events):
        if i%1000==0:check_cancel(cancel)
        u,g=e.user_key,e.gift_key;users[u].add(e);gifts[g].add(e);pairs[u,g].add(e);b=int(e.when.timestamp())//300;times[b][0]+=e.coins;times[b][1]+=e.qty;times[b][2]+=1
        j=0 if e.unit<=1 else 1 if e.unit<100 else 2 if e.unit<1000 else 3;price_groups[j][0]+=e.qty;price_groups[j][1]+=e.coins
        if e.en:en[g]=e.en
        if valid_ja(e.ja):ja[g]=e.ja
    us=sorted(users,key=lambda u:(-users[u].coins,u));gs=sorted(gifts,key=lambda g:(-gifts[g].coins,g)); by_user=defaultdict(list);by_gift=defaultdict(list)
    for u,g in pairs:by_user[u].append(g);by_gift[g].append(u)
    for u in us:by_user[u].sort(key=lambda g:(-pairs[u,g].coins,g))
    for g in gs:by_gift[g].sort(key=lambda u:(-pairs[u,g].coins,u))
    total=sum(b.coins for b in users.values());qty=sum(b.qty for b in users.values());peak=None
    # Adjacent bins across selected sessions are aggregated globally; no claim of
    # continuous coverage when connection logs are absent. Include single bins
    # in bounds, and explicitly label this as observed, not complete coverage.
    if times:
        best=max(set(times)|{k-1 for k in times},key=lambda k:(times.get(k,[0])[0]+times.get(k+1,[0])[0],-k));peak=(best,times.get(best,[0])[0]+times.get(best+1,[0])[0])
    return dict(users=users,gifts=gifts,pairs=pairs,us=us,gs=gs,by_user=by_user,by_gift=by_gift,total=total,qty=qty,times=dict(times),price_groups=price_groups,peak=peak,ja=ja,en=en)
