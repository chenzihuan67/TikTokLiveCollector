"""Read-only MCA sources, independent SQLite ledger adjacent to the configured Collector DB."""
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
import zipfile
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

import history_database
import contribution_floor

DEFAULT_ROOT = ""
_lock = threading.Lock()
_state = {"running": False}
SCHEMA = """
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, hash TEXT, ident TEXT, status TEXT, reason TEXT);
CREATE INDEX IF NOT EXISTS files_ident ON files(ident,hash);
CREATE TABLE IF NOT EXISTS reports(hash TEXT PRIMARY KEY, ident TEXT, room TEXT, start TEXT, end TEXT,
 day TEXT, month TEXT, mode TEXT, coins INTEGER, eligible INTEGER, status TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS evidence(hash TEXT, sheet TEXT, row INTEGER, cells TEXT, PRIMARY KEY(hash,sheet,row));
CREATE TABLE IF NOT EXISTS bills(hash TEXT, sheet TEXT, row INTEGER, account TEXT, nickname TEXT,
 slot TEXT, object TEXT, coins INTEGER, PRIMARY KEY(hash,sheet,row));
CREATE INDEX IF NOT EXISTS bills_account ON bills(account,hash);
CREATE TABLE IF NOT EXISTS links(id INTEGER PRIMARY KEY,room TEXT,account TEXT,uid TEXT,
 first TEXT,last TEXT,proof TEXT,revoked INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS links_uid ON links(uid,room,revoked);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT);
CREATE TABLE IF NOT EXISTS parsed_names(hash TEXT PRIMARY KEY, stem TEXT);
CREATE TABLE IF NOT EXISTS spans(hash TEXT PRIMARY KEY,lo TEXT,hi TEXT);
CREATE TABLE IF NOT EXISTS gift_times(hash TEXT,stamp TEXT,PRIMARY KEY(hash,stamp));
CREATE TABLE IF NOT EXISTS withheld(hash TEXT PRIMARY KEY,reason TEXT);
CREATE TABLE IF NOT EXISTS contribution_windows(room TEXT,identity TEXT,hash TEXT,lo TEXT,hi TEXT,coins INTEGER,PRIMARY KEY(room,identity,hash)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS contribution_proof(room TEXT,uid TEXT,floor INTEGER,collector INTEGER,mca INTEGER,possible_overlap INTEGER,periods TEXT,PRIMARY KEY(room,uid)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS audience_mca(room TEXT,identity TEXT,owner_uid TEXT,handle TEXT,coins INTEGER,days INTEGER,first_day TEXT,last_day TEXT,
 PRIMARY KEY(room,identity)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS audience_mca_uid ON audience_mca(room,owner_uid);
CREATE TABLE IF NOT EXISTS audience_mca_days(room TEXT,identity TEXT,day TEXT,end TEXT,coins INTEGER,PRIMARY KEY(room,identity,day)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS audience_mca_handles(room TEXT,identity TEXT,account TEXT,coins INTEGER,collections INTEGER,days INTEGER,PRIMARY KEY(room,identity,account)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS audience_mca_history(room TEXT,identity TEXT,handle TEXT,month TEXT,coins INTEGER,collections INTEGER);
CREATE INDEX IF NOT EXISTS audience_mca_history_uid ON audience_mca_history(room,identity);
CREATE INDEX IF NOT EXISTS mca_manual_account ON links(room,account,first,last);
CREATE TABLE IF NOT EXISTS account_owners(name TEXT,uid TEXT,PRIMARY KEY(name,uid));
CREATE INDEX IF NOT EXISTS account_uid ON account_owners(uid);
CREATE TABLE IF NOT EXISTS account_hits(room TEXT,account TEXT,hash TEXT,uid TEXT,observation INTEGER,PRIMARY KEY(hash,account));
CREATE INDEX IF NOT EXISTS hits_uid ON account_hits(uid,room);
CREATE TABLE IF NOT EXISTS choices(ident TEXT PRIMARY KEY, hash TEXT, versions TEXT, proof TEXT);
CREATE TABLE IF NOT EXISTS published(hash TEXT PRIMARY KEY);
CREATE VIEW IF NOT EXISTS active AS SELECT r.* FROM published p JOIN reports r ON r.hash=p.hash;
"""


def location():
    db = history_database._dbpath(history_database._load_config())
    return db.with_name(db.name+".mca.sqlite3")


def connect(path, write=False):
    if write:
        path.parent.mkdir(parents=True,exist_ok=True)
        db=sqlite3.connect(path,timeout=2)
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
    else:
        db=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.4)
        db.execute("BEGIN")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='account_hits'").fetchone():
        db.execute("CREATE TEMP TABLE account_hits(room,account,hash,uid,observation)")
        db.execute("CREATE TEMP TABLE account_owners(name,uid)")
    db.execute("""CREATE TEMP VIEW valid_links AS SELECT room,account,uid,first,last,NULL hash,revoked FROM links
 UNION ALL SELECT h.room,h.account,h.uid,substr(a.start,1,10),substr(a.end,1,10),h.hash,0
 FROM account_hits h JOIN active a USING(hash)
 WHERE NOT EXISTS(SELECT 1 FROM links l WHERE l.room=h.room AND l.account=h.account
 AND l.first<=substr(a.end,1,10) AND l.last>=substr(a.start,1,10))""")
    if write and not db.execute("SELECT 1 FROM meta WHERE k='identity_scope_v1'").fetchone():
        # Upgrade derived data in one transaction. Input reports and manual links survive.
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM meta WHERE k='identity_scope_v1'").fetchone():
                db.execute("DELETE FROM account_hits")
                db.execute("DELETE FROM meta WHERE k IN ('account_index','account_summary') OR k LIKE 'activity:%'")
                publish_audience_totals(db)
                db.execute("INSERT INTO meta VALUES('identity_scope_v1','1')")
                db.execute("INSERT OR REPLACE INTO meta VALUES('revision',?)",(str(time.time_ns()),))
    elif not write and not db.execute("SELECT 1 FROM meta WHERE k='identity_scope_v1'").fetchone():
        # Legacy projections are readable again after the automatic writer migrates them.
        for table in ('account_hits','audience_mca_days','audience_mca_history','audience_mca_handles','contribution_proof'):
            if db.execute("SELECT 1 FROM main.sqlite_master WHERE name=?", (table,)).fetchone():
                db.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM main.{table} WHERE 0")
    db.row_factory=sqlite3.Row
    return db


def normalize_room(s):
    return str(s or "").strip().lstrip("@").lower()


def objects(rows):
    return [dict(r) for r in rows]


def save_span(db,parser,summary,path,digest):
    """Source-attested filename offset plus observed extrema, for overlap checks only."""
    f=parser.FILE.fullmatch(path.stem)
    if not f:return
    try:
        m=parser.meta(summary,[parser.START,parser.END])
        a,b=[parser.stamp(m[k],0) for k in (parser.START,parser.END)]
        first,last=[parser.stamp(f[i].replace('_',':'),0) for i in (1,2)]
        shift=first-a
        if b<a or last-b!=shift or shift not in (timedelta(),timedelta(hours=9)):return
        stamps={parser.stamp(r[parser.GIFT[0]],n)+shift for n,r in parser.records(summary,parser.GIFT)}
    except parser.Issue:return
    db.execute("INSERT INTO spans VALUES(?,?,?)",(digest,min(stamps|{first}).isoformat(),max(stamps|{last}).isoformat()))
    db.executemany("INSERT INTO gift_times VALUES(?,?)",((digest,v.isoformat()) for v in stamps))


def check_overlaps(db):
    db.execute("DELETE FROM withheld")
    db.execute("""INSERT INTO withheld SELECT a.hash,'缺少可核实的时间范围，暂缓跨场汇总'
                  FROM active a LEFT JOIN spans s USING(hash) WHERE s.hash IS NULL AND a.coins>0""")
    prior=[]
    for room,key,lo,hi in db.execute("SELECT room,a.hash,lo,hi FROM active a JOIN spans USING(hash) WHERE coins>0 ORDER BY room,lo"):
        prior=[v for v in prior if v[0]==room and v[2]>=lo]
        for _,other,stop in prior:
            end=min(hi,stop)
            # If both sets have gifts in the shared interval, publishing them together could double count.
            if all(db.execute("SELECT 1 FROM gift_times WHERE hash=? AND stamp BETWEEN ? AND ? LIMIT 1",(k,lo,end)).fetchone() for k in (other,key)):
                db.executemany("INSERT OR IGNORE INTO withheld VALUES(?,'两份场报在重叠时段均有礼物，待核验')",[(other,),(key,)])
        prior.append((room,key,hi))
    db.execute("DELETE FROM published WHERE hash IN (SELECT hash FROM withheld)")

def import_file(db,path,rel):
    import mca_parser as p
    old=db.execute("SELECT ident,hash,status,reason FROM files WHERE path=?",(rel,)).fetchone()
    ident=old[0] if old else ""
    before=path.stat()
    with path.open("rb") as f:
        sha=hashlib.sha256()
        for block in iter(lambda:f.read(1024*1024),b""):sha.update(block)
        digest=sha.hexdigest()
        saved=db.execute("SELECT * FROM reports WHERE hash=?",(digest,)).fetchone()
        # Filename is time/mode evidence: a renamed copy must be revalidated.
        basis=db.execute("SELECT stem FROM parsed_names WHERE hash=?",(digest,)).fetchone()
        if saved and basis and basis[0]=='ledger2:'+path.stem and path.suffix.lower()!='.xls':
            after=path.stat()
            if (before.st_mtime_ns,before.st_size)!=(after.st_mtime_ns,after.st_size):
                raise RuntimeError("文件在扫描中变化，请重试："+rel)
            return digest,saved['ident'],saved['status'],saved['reason']
        status='UNSUPPORTED';reason='legacy XLS'
        if path.suffix.lower()!='.xls':
            a=p.Audit()
            db.execute("SAVEPOINT workbook")
            try:
                with zipfile.ZipFile(f) as z:
                    if sum(i.file_size for i in z.infolist())>256*1024**2:raise ValueError("expanded_size_limit")
                    if len(z.namelist())!=len(set(z.namelist())):raise ValueError("duplicate_zip_parts")
                f.seek(0);book=p.load_workbook(f,read_only=True,data_only=False,keep_links=False)
                try:status=p.inspect(book,path.stem,a)
                finally:book.close()
                reason=json.dumps(a.issues,ensure_ascii=False)
                if hasattr(a,'rows'):
                    data=a.rows;summary=data[p.SUMMARY]
                    fields=["采集设备的ID/Device ID","房间号/Room id","采集编号/Collection id"]
                    identity=p.meta(summary,fields)
                    ident=json.dumps([str(identity[k]) for k in fields],ensure_ascii=False)
                    room=normalize_room(identity[fields[1]])
                    mode_issues=[i[-1] for i in a.issues if i[0]=='mode']
                    mode_ok=(a.dim['mode']=='PASS' or (bool(mode_issues) and
                             all(code in ('unknown_extension_header','missing_extension_value') for code in mode_issues)))
                    eligible=(a.dim['structure']==a.dim['gift']=='PASS' and mode_ok
                              and a.stats.get('four_way')=='PASS'
                              and all(i[-1] in {'repeated_account_rows','giver_count','member_giver_count',
                                                 'repeated_account_requires_review'} for i in a.issues if i[0]=='billing')
                              and a.dim['billing'] in ('PASS','REVIEW'))
                    start=end=day=month=None
                    if a.dim['time']=='PASS':
                        m=p.meta(summary,[p.START,p.END]);shift=timedelta(hours=a.stats['offset_hours'])
                        start,end=[(p.stamp(m[k],0)+shift).isoformat() for k in (p.START,p.END)]
                        if start[:10]==end[:10]:day=start[:10]
                        if start[:7]==end[:7]:month=start[:7]
                    if saved:
                        for table in ('reports','spans','gift_times','evidence','bills'):
                            db.execute(f"DELETE FROM {table} WHERE hash=?",(digest,))
                    db.execute("INSERT OR REPLACE INTO parsed_names VALUES(?,?)",(digest,'ledger2:'+path.stem))
                    db.execute("INSERT INTO reports VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (digest,ident,room,start,end,day,month,a.stats.get('mode'),a.stats.get('reported'),int(eligible),status,reason))
                    if eligible:save_span(db,p,summary,path,digest)
                    for sheet,rows in data.items():
                        db.executemany("INSERT INTO evidence VALUES(?,?,?,?)",
                            ((digest,sheet,n,json.dumps(r,ensure_ascii=False,default=str)) for n,r in rows.items()))
                        if eligible and (sheet==p.USERS or sheet==p.UNALLOC or p.CAST.fullmatch(sheet)):
                            user=sheet==p.USERS
                            price=p.USER_AMT if user else p.CAST_AMT
                            obj=None
                            if p.CAST.fullmatch(sheet):
                                k=p.CAST.fullmatch(sheet)[1];key="主播"+k+"昵称/cast "+k+" nickname"
                                obj=str(p.meta(rows,[key])[key])
                            elif sheet==p.UNALLOC:obj="未归属"
                            db.executemany("INSERT INTO bills VALUES(?,?,?,?,?,?,?,?)",
                                ((digest,sheet,n,r[p.RANK[2]].split('/@',1)[1],r[p.RANK[1]],
                                  None if user else sheet,obj,int(r[price]))
                                 for n,r in p.records(rows,p.RANK+[price]+(p.LEVELS if user else []))))
                if status=='NOT_MCA' and old and old[0]:status='REVIEW';reason='previously_mca'
            except p.Issue as e:
                db.execute("ROLLBACK TO workbook")
                status='REVIEW' if e.review else 'FAIL';reason=e.code
                if status=='REVIEW' and ident:status='FAIL' # cannot publish unidentified revision
            except (ValueError,KeyError,zipfile.BadZipFile,IndexError,SyntaxError) as e:
                db.execute('ROLLBACK TO workbook')
                status='ERROR';reason=type(e).__name__
            finally:db.execute('RELEASE workbook')
    after=path.stat()
    if (before.st_mtime_ns,before.st_size)!=(after.st_mtime_ns,after.st_size):
        raise RuntimeError("文件在扫描中变化，请重试："+rel)
    return digest,ident,status,reason


def versions(db,ident):
    return [row[0] for row in db.execute("SELECT DISTINCT hash FROM files WHERE ident=? ORDER BY hash",(ident,))]


def publish(db):
    db.execute("DELETE FROM published")
    db.execute("""INSERT INTO published SELECT MIN(f.hash) FROM files f LEFT JOIN reports r ON r.hash=f.hash
                  WHERE f.ident<>'' GROUP BY f.ident HAVING COUNT(DISTINCT f.hash)=1
                  AND MIN(f.status IN ('OK','REVIEW'))=1 AND MIN(COALESCE(r.eligible,0))=1""")
    for ident,digest,signature in db.execute("SELECT ident,hash,versions FROM choices").fetchall():
        if json.dumps(versions(db,ident))!=signature:
            db.execute("DELETE FROM choices WHERE ident=?",(ident,))
            continue
        db.execute("""INSERT OR IGNORE INTO published SELECT r.hash FROM reports r JOIN files f ON f.hash=r.hash
                      WHERE r.ident=? AND r.hash=? AND r.eligible=1 GROUP BY r.hash
                      HAVING MIN(f.status IN ('OK','REVIEW'))=1""",(ident,digest))

    check_overlaps(db)


def choose(body):
    digest=body.get('hash','');proof=body.get('proof','').strip()
    with closing(connect(location(),True)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        r=db.execute("SELECT ident FROM reports WHERE hash=? AND eligible=1",(digest,)).fetchone()
        if not r or not proof:raise ValueError("请选择已通过账单核验的文件并填写依据")
        ident=r[0];v=versions(db,ident)
        if len(v)<2 or digest not in v or body.get('versions')!=v:raise ValueError("版本列表已变化，请重新查看")
        db.execute("INSERT OR REPLACE INTO choices VALUES(?,?,?,?)",(ident,digest,json.dumps(v),proof))
        publish(db)
        publish_audience_totals(db)
        if not db.execute("SELECT 1 FROM published WHERE hash=?",(digest,)).fetchone():raise ValueError("文件路径证据仍有冲突")
        db.execute("DELETE FROM meta WHERE k LIKE 'activity:%'")
        db.execute("INSERT OR REPLACE INTO meta VALUES('revision',?)",(str(time.time_ns()),))
    return {'ok':True}


def file_page(q):
    path=location()
    if not path.exists():return {'rows':[]}
    offset=max(0,int(q.get('offset') or 0));term=q.get('term','')
    with closing(connect(path)) as db:
        rows=objects(db.execute("""SELECT f.path,f.ident,f.status,f.hash,CASE WHEN p.hash IS NULL THEN 0 ELSE 1 END published,
             r.room,r.mode,r.day,r.coins,f.reason,CASE WHEN f.ident<>'' AND EXISTS
             (SELECT 1 FROM files g WHERE g.ident=f.ident AND g.hash<>f.hash) THEN 1 ELSE 0 END conflict
             FROM files f LEFT JOIN reports r ON r.hash=f.hash LEFT JOIN published p ON p.hash=f.hash
             WHERE instr(f.path,?)>0 ORDER BY f.path LIMIT 100 OFFSET ?""",(term,offset)))
        for row in rows:
            if row["conflict"]:row["versions"]=versions(db,row["ident"])
        return {"rows":rows}

def rebuild(root,path):
    if not root.is_dir():raise ValueError("找不到报表根目录")
    with closing(connect(path,True)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TEMP TABLE before_scan AS SELECT * FROM active")
        db.execute("CREATE TEMP TABLE seen(path TEXT PRIMARY KEY, hash TEXT, stem TEXT)")
        def stop(e):raise e
        for directory,dirs,files in os.walk(root,onerror=stop):
            for sub in dirs:
                item=Path(directory)/sub
                if item.is_symlink() or getattr(item.lstat(),'st_file_attributes',0)&stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError("目录含联接，覆盖范围未确认："+str(item))
            for name in sorted(files):
                f=Path(directory)/name
                if name.startswith('~$') or f.suffix.lower() not in ('.xlsx','.xlsm','.xls'):continue
                rel=f.relative_to(root).as_posix()
                while history_database._ACTIVITY():
                    with _lock:_state['paused']=True
                    time.sleep(2)
                with _lock:_state['paused']=False
                result=import_file(db,f,rel)
                db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)",(rel,*result))
                db.execute("INSERT INTO seen VALUES(?,?,?)",(rel,result[0],f.stem))
                with _lock:_state['scanned']=_state.get('scanned',0)+1
        if not db.execute("SELECT 1 FROM seen LIMIT 1").fetchone():raise ValueError("所选目录没有 Excel，保留上次结果")
        db.execute("DELETE FROM files WHERE path NOT IN (SELECT path FROM seen)")
        db.execute("""UPDATE files SET status='FAIL',reason='conflicting_filename_evidence'
                      WHERE hash IN (SELECT hash FROM seen GROUP BY hash HAVING COUNT(DISTINCT stem)>1)
                      AND hash IN (SELECT hash FROM reports)""")
        publish(db)
        changed=any(db.execute(f"SELECT * FROM {a} EXCEPT SELECT * FROM {b} LIMIT 1").fetchone()
                    for a,b in [('active','before_scan'),('before_scan','active')])
        if changed:
            publish_audience_totals(db)
            db.execute("DELETE FROM meta WHERE k LIKE 'activity:%'")
            db.execute("INSERT OR REPLACE INTO meta VALUES('revision',?)",(str(time.time_ns()),))
        baseline_file=Path(__file__).with_name('mca_v01_paths.sha256')
        previous=set(baseline_file.read_text().splitlines()) if baseline_file.exists() else set()
        coverage={'previous':len(previous),'found':0,'strict_ok':0,'review':0,'published_paths':0}
        for entry in db.execute("SELECT f.path,f.status,p.hash FROM files f LEFT JOIN published p ON p.hash=f.hash"):
            if hashlib.sha256(entry[0].encode('utf8')).hexdigest() in previous:
                coverage['found']+=1
                coverage['strict_ok']+=int(entry[1]=='OK')
                coverage['review']+=int(entry[1]=='REVIEW')
                coverage['published_paths']+=int(entry[2] is not None)
        coverage['missing']=coverage['previous']-coverage['found']
        db.execute("INSERT OR REPLACE INTO meta VALUES('coverage',?)",(json.dumps(coverage),))
        db.executemany("INSERT OR REPLACE INTO meta VALUES(?,?)",[('root',str(root)),('published',datetime.now().isoformat(timespec='seconds'))])


def job_status():
    with _lock:return dict(_state)


def start(root):
    root=str(root or DEFAULT_ROOT).strip()
    if not root:raise ValueError("Please select the MCA report directory.")
    root=Path(root).expanduser().resolve();path=location()
    with _lock:
        if _state.get('running'):return dict(_state)
        _state.update(running=True,scanned=0,error='',task='import')
    def work():
        try:
            rebuild(root,path)
            refresh_accounts(path)
        except Exception as e:
            with _lock:_state['error']=str(e)
        finally:
            with _lock:_state['running']=False
    threading.Thread(target=work,daemon=True,name="MCA single workbook reader").start()
    return dict(_state)


def account_name(value):
    value=str(value or '').strip()
    match=re.fullmatch(r'https?://(?:www\.|m\.)?tiktok\.com/@([a-z0-9._]+)/?(?:[?#].*)?',value,re.I)
    if match:value=match[1]
    value=value.removeprefix('@').lower()
    return value if re.fullmatch(r'[a-z0-9._]+',value) else ''


def account_signature(source,db,allowed):
    filename=source.execute('PRAGMA database_list').fetchone()[2]
    fingerprint=hashlib.sha256(json.dumps([filename,Path(filename).stat().st_ino]).encode())
    if allowed:
        for r in source.execute('SELECT id,digest_sha256,started_at FROM revisions ORDER BY id'):
            if r[0] in allowed:fingerprint.update(json.dumps(tuple(r)).encode())
    for r in db.execute("SELECT hash,room,start,end FROM active ORDER BY hash"):
        fingerprint.update(json.dumps(tuple(r)).encode())
    return fingerprint.hexdigest()


def publish_audience_totals(db):
    # Account-level history. Each user-bill row contributes once; cast allocations are another view of it.
    db.execute("DROP TABLE IF EXISTS temp.account_receipts")
    db.execute("""CREATE TEMP TABLE account_receipts AS
        WITH receipts AS (SELECT a.room,lower(b.account) handle,a.day,a.end,a.month,a.hash,b.coins,
        (SELECT CASE WHEN COUNT(DISTINCT l.uid)=1 THEN MIN(l.uid) END
         FROM valid_links l WHERE l.room=a.room AND l.account=b.account AND l.revoked=0
         AND (l.hash IS NULL OR l.hash=a.hash) AND l.first<=substr(a.start,1,10)
         AND l.last>=substr(a.end,1,10)) uid
        FROM active a JOIN bills b USING(hash)
        WHERE b.slot IS NULL AND b.coins>0)
        SELECT *,COALESCE(uid,'@'||handle) identity FROM receipts""")
    db.execute("DELETE FROM audience_mca")
    db.execute("""INSERT INTO audience_mca SELECT room,identity,uid,MIN(handle),SUM(coins),
        NULLIF(COUNT(DISTINCT day),0),MIN(day),MAX(day) FROM account_receipts GROUP BY room,identity""")
    db.execute("DELETE FROM audience_mca_days")
    db.execute("""INSERT INTO audience_mca_days SELECT room,identity,day,MIN(end),SUM(coins)
        FROM account_receipts WHERE day IS NOT NULL GROUP BY room,identity,day""")
    db.execute("DELETE FROM audience_mca_handles")
    db.execute("""INSERT INTO audience_mca_handles SELECT room,identity,handle,SUM(coins),COUNT(DISTINCT hash),NULLIF(COUNT(DISTINCT day),0)
        FROM account_receipts GROUP BY room,identity,handle""")
    db.execute("DELETE FROM audience_mca_history")
    db.execute("""INSERT INTO audience_mca_history SELECT room,identity,handle,month,SUM(coins),COUNT(DISTINCT hash)
        FROM account_receipts GROUP BY room,identity,handle,month""")
    db.execute("DELETE FROM contribution_windows")
    db.execute("""INSERT INTO contribution_windows SELECT r.room,r.identity,r.hash,
        COALESCE(substr(s.lo,1,19),r.day||'T00:00:00',r.month||'-01T00:00:00'),
        COALESCE(substr(s.hi,1,19),r.day||'T23:59:59',date(r.month||'-01','+1 month','-1 day')||'T23:59:59'),SUM(r.coins)
        FROM account_receipts r LEFT JOIN spans s USING(hash)
        GROUP BY r.room,r.identity,r.hash""")
    db.execute("DELETE FROM contribution_proof")
    db.execute("DELETE FROM meta WHERE k IN ('floor_plan','floor_plan_digest')")
    db.execute("DROP TABLE temp.account_receipts")
    db.execute("INSERT OR REPLACE INTO meta VALUES('ranking_revision',?)",(str(time.time_ns()),))


def ranking_status():
    path=location()
    if not path.exists():return {'state':'absent'}
    try:
        with closing(connect(path)) as db:
            row=db.execute("SELECT v FROM meta WHERE k='ranking_revision' AND EXISTS(SELECT 1 FROM meta WHERE k='identity_scope_v1')").fetchone()
            return {'state':'ready','revision':row[0]} if row else {'state':'pending'}
    except (OSError,sqlite3.Error):return {'state':'unavailable'}


def start_account_watcher():
    def check():
        import audience_analytics as audience
        path=location()
        if history_database._ACTIVITY() or not path.exists() or job_status().get('running'):return
        source=audience._reader()
        if source is None:
            if ranking_status().get('state')=='pending':start_accounts()
            return
        with closing(source),closing(connect(path)) as db:
            source.execute("BEGIN")
            allowed,_=audience._source_plan(source)
            previous=db.execute("SELECT v FROM meta WHERE k='account_index'").fetchone()
            if db.execute("SELECT 1 FROM meta WHERE k='identity_scope_v1'").fetchone() and previous and previous[0]==account_signature(source,db,allowed) and db.execute("SELECT 1 FROM meta WHERE k='floor_plan'").fetchone():return
        start_accounts()

    def watch():
        while not history_database._STOP.is_set():
            try:check()
            except (sqlite3.Error,OSError) as exc:
                with _lock:
                    if not _state.get('running'):_state['error']=str(exc)
            history_database._STOP.wait(60)
    threading.Thread(target=watch,daemon=True,name='MCA automatic account matching').start()


def refresh_accounts(path):
    import audience_analytics as audience
    from bisect import bisect_right
    from collections import defaultdict
    source=audience._reader()
    if source is None:
        with closing(connect(path,True)) as db,db:
            publish_audience_totals(db)
        return
    with closing(source),closing(connect(path,True)) as db,db:
        source.execute('BEGIN')
        allowed,_=audience._source_plan(source)
        db.execute('BEGIN IMMEDIATE')
        key=account_signature(source,db,allowed)
        old=db.execute("SELECT v FROM meta WHERE k='account_index'").fetchone()
        if old and old[0]==key:
            if not db.execute("SELECT 1 FROM meta WHERE k='floor_plan'").fetchone():
                publish_audience_totals(db)
                contribution_floor.build(source,db,allowed)
            return
        reports=db.execute("""SELECT a.room,b.account,a.hash,a.start,a.end FROM active a JOIN bills b USING(hash)
            WHERE b.slot IS NULL GROUP BY a.hash,b.account ORDER BY a.hash,b.account""").fetchall()
        wanted={account_name(r[1]) for r in reports}
        wanted.discard('')
        owners=defaultdict(set)
        intervals=defaultdict(list)
        for room,account,digest,start,end in reports:
            if start and end:intervals[room,account_name(account)].append((start,end,digest,account))
        windows={}
        for k,spans in intervals.items():
            spans.sort()
            latest=''
            stops=[]
            for _,end,_,_ in spans:
                latest=max(latest,end)
                stops.append(latest)
            windows[k]=([r[0] for r in spans],stops,spans)
        hits={}
        for rev in allowed:
            rows=source.execute("SELECT id,user_id,target,event_time,raw_line FROM observations WHERE revision_id=?",(rev,))
            for index,row in enumerate(rows):
                if index%256==0 and history_database._ACTIVITY():raise ValueError('直播期间暂停账号匹配，停播后自动重试')
                raw=audience._parse(row)
                st=raw.get('structured')
                user=st.get('user') if isinstance(st,dict) else None
                if not isinstance(user,dict):continue
                uid=str(user.get('user_id') or '')
                if uid!=row['user_id'] or not re.fullmatch(r'[1-9][0-9]{5,24}',uid):continue
                name=account_name(user.get('unique_id') or user.get('display_id'))
                if not name or name not in wanted:continue
                owners[name].add(uid)
                when=contribution_floor.source_second(raw,audience,history_database)
                room=normalize_room(row['target'])
                if not when or len(when)!=19 or (room,name) not in windows:continue
                stamp=when
                starts,stops,spans=windows[room,name]
                i=bisect_right(starts,stamp)-1
                while i>=0 and stops[i]>=stamp:
                    _,end,digest,original=spans[i]
                    if end>=stamp:hits.setdefault((room,original,digest),(uid,row['id']))
                    i-=1
        db.execute("DELETE FROM account_owners")
        db.execute("DELETE FROM account_hits")
        db.executemany("INSERT INTO account_owners VALUES(?,?)",((name,uid) for name,uids in owners.items() for uid in uids))
        db.executemany("INSERT INTO account_hits VALUES(?,?,?,?,?)",
            ((*k,*v) for k,v in hits.items() if len(owners[account_name(k[1])])==1))
        publish_audience_totals(db)
        contribution_floor.build(source,db,allowed)
        matched=sum(len(owners[name])==1 for name in wanted)
        ambiguous=sum(len(owners[name])>1 for name in wanted)
        summary=dict(total=len(wanted),matched=matched,ambiguous=ambiguous,
                     missing=len(wanted)-matched-ambiguous,at=datetime.now().isoformat(timespec='seconds'))
        db.execute("INSERT OR REPLACE INTO meta VALUES('account_summary',?)",(json.dumps(summary),))
        db.execute("INSERT OR REPLACE INTO meta VALUES('account_index',?)",(key,))
        db.execute("DELETE FROM meta WHERE k LIKE 'activity:%'")
        db.execute("INSERT OR REPLACE INTO meta VALUES('revision',?)",(str(time.time_ns()),))


def start_accounts():
    path=location()
    with _lock:
        if not path.exists() or _state.get('running') or history_database._ACTIVITY():return dict(_state)
        _state.update(running=True,task='accounts',error='',scanned=0)
    def work():
        try:refresh_accounts(path)
        except Exception as e:
            with _lock:_state['error']=str(e)
        finally:
            with _lock:_state['running']=False
    threading.Thread(target=work,daemon=True,name='MCA account lookup').start()
    return dict(_state)


def link(body):
    path=location()
    if not path.exists():raise ValueError("请先导入 MCA")
    with closing(connect(path,True)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM meta WHERE k LIKE 'activity:%'")
        db.execute("INSERT OR REPLACE INTO meta VALUES('revision',?)",(str(time.time_ns()),))
        if body.get('revoke'):
            db.execute("UPDATE links SET revoked=1 WHERE id=?",(int(body['revoke']),))
            publish_audience_totals(db)
            return {'ok':True}
        room=normalize_room(body.get('room'));account=body['account'].strip().lstrip('@')
        uid=body['uid'].strip();proof=body['proof'].strip()
        first,last=[date.fromisoformat(body[k]).isoformat() for k in ('first','last')]
        if not re.fullmatch(r'[1-9][0-9]{5,24}',uid) or not proof or first>last:raise ValueError("核对 UID、有效日期及证据说明")
        if not db.execute("SELECT 1 FROM bills b JOIN active a USING(hash) WHERE room=? AND account=? LIMIT 1",(room,account)).fetchone():
            raise ValueError("该房间没有这一账号的已对账记录")
        if db.execute("SELECT 1 FROM links WHERE room=? AND account=? AND revoked=0 AND first<=? AND last>=?",(room,account,last,first)).fetchone():
            raise ValueError("有效期重叠，请先核对现有关联")
        db.execute("INSERT INTO links(room,account,uid,first,last,proof) VALUES(?,?,?,?,?,?)",(room,account,uid,first,last,proof))
        publish_audience_totals(db)
    return {'ok':True}


JOINED=""" FROM valid_links l JOIN bills b ON b.account=l.account JOIN active a ON a.hash=b.hash AND a.room=l.room
 WHERE (l.hash IS NULL OR l.hash=a.hash) AND l.revoked=0 AND l.uid=? AND l.room=? AND substr(a.start,1,10)>=l.first AND substr(a.end,1,10)<=l.last """


def profile(uid,target):
    path=location();room=normalize_room(target)
    if not path.exists() or not room:return {}
    with closing(connect(path)) as db:
        args=(uid,room)
        days=[r[0] for r in db.execute("SELECT DISTINCT day"+JOINED+" AND b.slot IS NULL AND b.coins>0 AND day IS NOT NULL ORDER BY day",args)]
        monthly=objects(db.execute("SELECT month,SUM(b.coins) coins,COUNT(DISTINCT a.hash) collections"+JOINED+
                        " AND b.slot IS NULL GROUP BY month ORDER BY month",args))
        account_history=[];account_days=[];account_months=[];daily_amounts=[]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='audience_mca_days'").fetchone():
            account_history=objects(db.execute("SELECT account,coins,collections,days FROM audience_mca_handles WHERE room=? AND identity=? ORDER BY coins DESC",(room,uid)))
            account_months=objects(db.execute("SELECT handle,month,coins,collections FROM audience_mca_history WHERE room=? AND identity=? ORDER BY month DESC,handle",(room,uid)))
            daily_amounts=objects(db.execute("SELECT day,coins FROM audience_mca_days WHERE room=? AND identity=? ORDER BY day",(room,uid)))
            account_days=[r['day'] for r in daily_amounts]
        proof=None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='contribution_proof'").fetchone():
            row=db.execute("SELECT p.*,v AS plan FROM contribution_proof p JOIN meta ON k='floor_plan_digest' WHERE room=? AND uid=?",(room,uid)).fetchone()
            if row:proof=dict(row)
        return {'proof':proof,'daily_amounts':daily_amounts,'account_months':account_months,'account_days':account_days,'account_history':account_history,'days':days,'monthly':monthly,'objects':objects(db.execute("SELECT a.hash,a.start,b.slot,b.object,SUM(b.coins) coins"+JOINED+
                        " AND b.slot IS NOT NULL AND b.coins>0 GROUP BY a.hash,b.slot ORDER BY a.start DESC,coins DESC LIMIT 100",args))}


def prior(uid,target,handle=''):
    """One indexed lookup per cached history fetch; only completed, dated collections."""
    path=location()
    if not path.exists() or not target:return {}
    with closing(connect(path)) as db:
        r=db.execute("SELECT MIN(day) first_day, MIN(a.end) first_end"+JOINED+
                     " AND b.slot IS NULL AND b.coins>0 AND day IS NOT NULL AND a.end<strftime('%Y-%m-%dT%H:%M:%S','now','+9 hours')",
                     (uid,normalize_room(target))).fetchone()
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='audience_mca_days'").fetchone():
            older=db.execute("SELECT day first_day,end first_end FROM audience_mca_days WHERE room=? AND identity=? AND end<strftime('%Y-%m-%dT%H:%M:%S','now','+9 hours') ORDER BY day LIMIT 1",(normalize_room(target),uid)).fetchone()
            if older and (not r or not r[0] or older[1]<r[1]):r=older
        if not r or not r[0]:return {}
        result=dict(r)
        # A single named allocation in the latest dated collection is a cue, not a favourite.
        recent=objects(db.execute("SELECT a.hash,a.end,a.day,a.mode,b.slot,b.object"+JOINED+
            " AND b.coins>0 AND b.slot IS NOT NULL AND day IS NOT NULL AND a.end<strftime('%Y-%m-%dT%H:%M:%S','now','+9 hours')"
            " GROUP BY a.hash,b.slot ORDER BY a.end DESC LIMIT 2",(uid,normalize_room(target))))
        if recent and not recent[0]['slot'].startswith('未归属') and (len(recent)==1 or recent[1]['end']!=recent[0]['end']):
            result['allocation']=recent[0]
        return result


def overview(q):
    path=location()
    with _lock: state=dict(_state)
    out={'job':state,'root':DEFAULT_ROOT}
    if not path.exists():return out
    with closing(connect(path)) as db:
        out.update(dict(db.execute("SELECT k,v FROM meta WHERE k IN ('root','published')")))
        room=normalize_room(q.get('room'));account=account_name(q.get('account'))
        if q.get('account','').strip() and not account:raise ValueError('请输入 TikTok @账号或主页链接')
        activity=db.execute("SELECT v FROM meta WHERE k=?",('activity:'+room,)).fetchone()
        summary=db.execute("SELECT v FROM meta WHERE k='account_summary'").fetchone()
        scope_current=db.execute("SELECT 1 FROM meta WHERE k='identity_scope_v1'").fetchone()
        if summary and scope_current:out['account_summary']=json.loads(summary[0])
        if activity and scope_current:out['activity']=json.loads(activity[0])
        baseline=db.execute("SELECT v FROM meta WHERE k='coverage'").fetchone()
        if baseline:out['coverage']=json.loads(baseline[0])
        out['active_count']=db.execute("SELECT COUNT(*) FROM published").fetchone()[0]
        out['monthly']=objects(db.execute("""SELECT room,month,COUNT(*) collections,SUM(coins) coins FROM active
            WHERE (?='' OR room=?) GROUP BY room,month ORDER BY month DESC""",(room,room)))
        out['daily']=objects(db.execute("""SELECT a.room,a.day,COUNT(DISTINCT CASE WHEN b.coins>0 THEN b.account END) accounts,SUM(COALESCE(b.coins,0)) coins
            FROM active a LEFT JOIN bills b ON a.hash=b.hash AND b.slot IS NULL WHERE a.day IS NOT NULL
            AND (?='' OR a.room=?) GROUP BY a.room,a.day ORDER BY a.day DESC""",(room,room)))
        out['links']=objects(db.execute("SELECT * FROM links WHERE revoked=0 AND (?='' OR room=?) ORDER BY id DESC",(room,room)))
        out['issues']=objects(db.execute("""SELECT path,status,reason FROM files WHERE status NOT IN ('OK','NOT_MCA')
            UNION ALL SELECT path,'WITHHELD',w.reason FROM files JOIN withheld w USING(hash)
            UNION ALL SELECT path,'CONFLICT','同一采集编号存在多个版本；在场报列表核对发布状态' FROM files WHERE ident<>'' AND ident IN
            (SELECT ident FROM files GROUP BY ident HAVING COUNT(DISTINCT hash)>1) ORDER BY path"""))
        published_paths={r[0] for r in db.execute("SELECT path FROM files JOIN published USING(hash)")}
        for r in out['issues']:r['published']=r['path'] in published_paths
        out['counts']=dict(db.execute("SELECT status,count(*) FROM files GROUP BY status"))
        out['objects']=objects(db.execute("""SELECT a.room,a.month,b.object,SUM(b.coins) coins,COUNT(DISTINCT a.hash) collections
            FROM active a JOIN bills b USING(hash) WHERE b.slot IS NOT NULL AND (?='' OR a.room=?)
            GROUP BY a.room,a.month,b.object ORDER BY a.month DESC,coins DESC""",(room,room)))
        out['accounts']=objects(db.execute("""SELECT a.room,b.account,SUM(b.coins) coins,COUNT(DISTINCT a.hash) collections,
             COUNT(DISTINCT CASE WHEN b.coins>0 THEN a.day END) active_days FROM active a JOIN bills b USING(hash)
             WHERE b.slot IS NULL AND (?='' OR room=?) AND (?='' OR b.account=? COLLATE NOCASE) GROUP BY a.room,b.account ORDER BY coins DESC LIMIT 100""",(room,room,account,account)))
        for row in out['accounts']:
            matches=list(db.execute("SELECT uid FROM account_owners WHERE name=? LIMIT 2",(account_name(row['account']),)))
            row['collector_uid']=matches[0][0] if len(matches)==1 else ('多个 UID' if matches else '未匹配')
        if account:
            out['rows']=objects(db.execute("""SELECT a.start,a.mode,b.sheet,b.row,b.nickname,b.object,b.coins,a.hash
               FROM bills b JOIN active a USING(hash) WHERE b.account=? COLLATE NOCASE AND (?='' OR a.room=?) ORDER BY a.start DESC,b.sheet,b.row""",(account,room,room)))
        return out


def evidence(digest,sheet,offset):
    with closing(connect(location())) as db:
        return {'paths':[r[0] for r in db.execute("SELECT path FROM files WHERE hash=?",(digest,))],
                'sheets':[r[0] for r in db.execute("SELECT DISTINCT sheet FROM evidence WHERE hash=?",(digest,))],
                'rows':objects(db.execute("SELECT row,cells FROM evidence WHERE hash=? AND sheet=? ORDER BY row LIMIT 100 OFFSET ?",(digest,sheet,max(0,int(offset)))))}


def attach_prior(history,uid,target,handle=''):
    try:
        item=prior(uid,target,handle)
        if item:return dict(history,mca=item)
    except (sqlite3.Error,OSError):
        pass  # Secondary source must never suppress a valid Collector card.
    return history


def prior_day(history,entry):
    from datetime import timezone
    day=(history.get('mca') or {}).get('first_day')
    if day:
        try:
            instant=datetime.fromisoformat(str(entry.get('time')).replace('Z','+00:00'))
            if instant.tzinfo and history['mca'].get('first_end') and history['mca']['first_end']<instant.astimezone(timezone(timedelta(hours=9))).replace(tzinfo=None).isoformat():
                return day
        except (ValueError,OverflowError):pass
    return None


def build_activity_snapshot(dbpath, room):
    """Publish day/month distinct-UID counts from one read snapshot of each source."""
    import audience_analytics as audience
    if not room:raise ValueError("请选择直播账号")
    if history_database._ACTIVITY():raise ValueError("跨源活跃快照请在停播后生成")
    refresh_accounts(dbpath)
    collector=audience._reader()
    if collector is None:raise ValueError("请先建立 Collector 历史库")
    with closing(collector),closing(connect(dbpath,True)) as db,db:
        collector.execute("BEGIN")
        allowed,signature=audience._source_plan(collector)
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TEMP TABLE observed(day TEXT, uid TEXT, sources INTEGER, PRIMARY KEY(day,uid)) WITHOUT ROWID")
        db.execute("""INSERT INTO observed SELECT DISTINCT a.day,l.uid,2 FROM active a JOIN bills b USING(hash)
          JOIN valid_links l ON (l.hash IS NULL OR l.hash=a.hash) AND l.room=a.room AND l.account=b.account AND l.revoked=0 AND a.day BETWEEN l.first AND l.last
          WHERE a.room=? AND a.day IS NOT NULL AND b.slot IS NULL AND b.coins>0""",(room,))
        db.execute("""INSERT OR IGNORE INTO observed SELECT day,identity,2 FROM audience_mca_days
            WHERE room=? AND identity NOT LIKE '@%'""",(room,))
        # Use Collector's existing source precedence and event identity rules.
        # Distinct viewers of this channel only; index reads run one viewer at a time.
        ids=collector.execute("SELECT DISTINCT user_id FROM observations WHERE lower(target) IN (?,?) AND user_id IS NOT NULL",(room,'@'+room))
        for (uid,) in ids:
            if history_database._ACTIVITY():raise RuntimeError("直播已开始，保留上次活跃快照")
            if not str(uid).isdigit():continue
            days=set()
            for item in audience._row_iter(collector,uid,allowed):
                if not item:continue
                row,_,_=item
                if normalize_room(row['target'])!=room:continue
                when=audience._dt(row['event_time']) or audience._dt(row['captured_at'])
                if when:days.add(when.date().isoformat())
            db.executemany("INSERT INTO observed VALUES(?,?,1) ON CONFLICT(day,uid) DO UPDATE SET sources=sources|1",((day,uid) for day in days))
        result=[]
        for length in (7,10):
            result+=objects(db.execute("""SELECT period,COUNT(*) users,SUM(c) collector,SUM(m) mca FROM
                (SELECT substr(day,1,?) period,uid,MAX(sources&1) c,MAX((sources&2)/2) m
                 FROM observed GROUP BY period,uid) GROUP BY period ORDER BY period DESC""",(length,)))
        db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",("activity:"+room,json.dumps({
            "at":datetime.now().isoformat(timespec='seconds'),"signature":signature,"rows":result})))


def start_activity(room):
    path=location();room=normalize_room(room)
    if not room:raise ValueError('请填写直播账号')
    if not path.exists():raise ValueError("请先导入 MCA")
    with _lock:
        if _state.get('running'):raise ValueError("已有任务进行中")
        _state.update(running=True,scanned=0,error='',task='activity')
    def work():
        try:build_activity_snapshot(path,room)
        except Exception as e:
            with _lock:_state['error']=str(e)
        finally:
            with _lock:_state['running']=False
    threading.Thread(target=work,daemon=True,name="MCA distinct active viewers").start()
    return dict(_state)


def revision():
    path=location()
    if path.exists():
        try:
            with closing(connect(path)) as db:
                row=db.execute("SELECT v FROM meta WHERE k='revision'").fetchone()
                if row:return (str(path),row[0])
        except sqlite3.Error:pass
    return None
