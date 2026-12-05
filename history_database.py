"""Integrated cross-session history database for TikTok LIVE Collector.

Optional, stdlib-only, same process and same Chrome HTTP service. Archive originals
are read-only. Imports are off the live-collection hot path. An observation can be
partial, malformed, unknown, or contested; raw evidence is kept byte-for-byte.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from tempfile import TemporaryDirectory
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from datetime import datetime, timezone

BASE = Path(__file__).resolve().parent
CONFIG = BASE / 'config' / 'history_database.json'
DEFAULT_DB = 'data/history/collector_history.sqlite3'
PREFERRED_DATA_ROOT = Path(r'C:\TikTokLiveSettingFile\TikTokLiveCollector\data')

def _preferred_root():
    # Existing directories only; never create a C: folder merely by scanning.
    try:
        if PREFERRED_DATA_ROOT.is_dir():
            return PREFERRED_DATA_ROOT.resolve()
    except OSError:
        pass
    return None


def _default_locations():
    preferred = _preferred_root()
    # A custom Collector storage root supplied by the caller remains the natural
    # scan root. On a fresh install it already resolves to preferred if available.
    scans = [_DEFAULT_ROOT] if _DEFAULT_ROOT else ([str(preferred)] if preferred else [])
    db = str(preferred / 'history' / 'collector_history.sqlite3') if preferred else DEFAULT_DB
    return db, scans
ARCHIVE_NAMES = {
    'events_clean.jsonl.gz', 'events_clean.jsonl',
    'events_canonical.jsonl.gz', 'events_canonical.jsonl',
    'events_raw.jsonl.gz', 'events_raw.jsonl',
    'protocol_watch.jsonl.gz', 'protocol_watch.jsonl',
    'treasure_wire_watch.jsonl.gz', 'treasure_wire_watch.jsonl',
    'direct_treasure_forensics.jsonl.gz', 'direct_treasure_forensics.jsonl',
}
_LOCK = threading.RLock()
_STATE = {'running': False, 'current': '', 'files_checked': 0, 'files_imported': 0,
          'events_imported': 0, 'error': '', 'errors': [], 'last_scan': None,
          'paused_for_live': False}
_STOP = threading.Event()
_ACTIVITY = lambda: False
_WORKER = None
_DEFAULT_ROOT = None
# Background archive discovery must yield to a long-running audience snapshot.
# Manual imports remain allowed; the snapshot pauses if one starts.
_AUTO_SCAN_GUARD = lambda: False


def set_auto_scan_guard(callback):
    global _AUTO_SCAN_GUARD
    _AUTO_SCAN_GUARD = callback if callback is not None else (lambda: False)



def init(live_active=None, default_archive=None):
    global _ACTIVITY, _DEFAULT_ROOT
    if live_active is not None:
        _ACTIVITY = live_active
    if default_archive is not None:
        _DEFAULT_ROOT = str(default_archive)
    _load_config()


def _load_config():
    default_db, default_roots = _default_locations()
    cfg = {'db_path': default_db, 'archive_roots': default_roots,
           'scan_interval_seconds': 120, 'enabled': True, 'min_user_level': 25,
           'min_fan_level': None, 'alerts_enabled': False}
    try:
        if CONFIG.exists():
            found = json.loads(CONFIG.read_text(encoding='utf-8-sig'))
            if isinstance(found, dict):
                cfg.update({k: v for k,v in found.items() if k in cfg})
    except (OSError, ValueError):
        pass
    if not isinstance(cfg['archive_roots'], list): cfg['archive_roots'] = []
    return cfg


def _save_config(c):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_name(CONFIG.name + '.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(c, f, ensure_ascii=False, indent=2)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, CONFIG)


def _dbpath(cfg):
    p = Path(os.path.expandvars(os.path.expanduser(str(cfg['db_path']))))
    if not p.is_absolute(): p = BASE / p
    return p.resolve()


def _connect(cfg, *, create=True):
    path = _dbpath(cfg)
    if not create and not path.exists(): return None
    if create: path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=3, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA busy_timeout=3000')
    if create:
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('PRAGMA synchronous=NORMAL')
        con.executescript('''
CREATE TABLE IF NOT EXISTS source_files(
  id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
  size_bytes INTEGER NOT NULL DEFAULT 0, mtime_ns INTEGER NOT NULL DEFAULT 0,
  active_revision INTEGER, status TEXT NOT NULL DEFAULT 'pending', last_error TEXT
);
CREATE TABLE IF NOT EXISTS revisions(
  id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES source_files(id),
  size_bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, started_at TEXT NOT NULL,
  completed_at TEXT, status TEXT NOT NULL DEFAULT 'importing', records INTEGER DEFAULT 0,
  digest_sha256 TEXT
);
CREATE TABLE IF NOT EXISTS observations(
  id INTEGER PRIMARY KEY, revision_id INTEGER NOT NULL REFERENCES revisions(id),
  line_no INTEGER NOT NULL, row_sha256 TEXT NOT NULL, event_time TEXT,
  captured_at TEXT, room_id TEXT, collector_session_id TEXT, target TEXT,
  user_id TEXT, nickname TEXT, user_level INTEGER, fan_level INTEGER,
  event_kind TEXT, msg_id TEXT, content TEXT, gift_id TEXT, gift_quantity INTEGER,
  gift_diamonds INTEGER, envelope_id TEXT, parse_state TEXT NOT NULL,
  raw_line BLOB NOT NULL, UNIQUE(revision_id,line_no)
);
CREATE INDEX IF NOT EXISTS db_obs_user ON observations(user_id, event_time DESC);
CREATE INDEX IF NOT EXISTS db_obs_rev ON observations(revision_id);
CREATE INDEX IF NOT EXISTS db_obs_room ON observations(room_id,event_time DESC);
CREATE INDEX IF NOT EXISTS db_obs_envelope ON observations(room_id,envelope_id);
CREATE TABLE IF NOT EXISTS alert_state(
  session_id TEXT NOT NULL,user_id TEXT NOT NULL,notified_at TEXT NOT NULL,
  PRIMARY KEY(session_id,user_id)
);
''')
        con.commit()
    return con


def _pick(obj, *paths):
    for path in paths:
        val = obj
        for segment in path.split('.'):
            val = val.get(segment) if isinstance(val, dict) else None
        if val is not None and val != '': return val
    return None


def _txt(v): return str(v) if v is not None else None


def _int(v):
    if isinstance(v, bool) or v is None: return None
    try: return int(v)
    except (ValueError, TypeError, OverflowError): return None


def _timestamp(v):
    if v is None: return None
    try:
        if isinstance(v, (int,float)) or (isinstance(v,str) and v.strip().isdigit()):
            n=float(v); n=n/1000 if n>1e11 else n
            if 946684800<n<4102444800:
                return datetime.fromtimestamp(n,timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError): pass
    return str(v)


def _normalize(obj):
    if not isinstance(obj,dict): obj = {'_unparsed_value': obj}
    st = obj.get('structured') if isinstance(obj.get('structured'),dict) else {}
    user = _pick(obj,'structured.user','user','structured.user_info','user_info')
    if not isinstance(user,dict): user={}
    gift = _pick(obj,'structured.gift','gift')
    if not isinstance(gift,dict): gift={}
    envelope = _pick(obj,'structured.envelope','structured.treasure_box','envelope','treasure_box')
    if not isinstance(envelope,dict): envelope={}
    kind=_txt(_pick(obj,'structured.type','kind','event_type','type','raw_event_class')) or 'unknown'
    # Never silently turn a nickname into a stable TikTok identity.
    uid=_pick(user,'user_id','id') or _pick(envelope,'sender_user_id') or _pick(st,'user_id','sender_user_id') or _pick(obj,'user_id','sender_user_id')
    nick=_pick(user,'nickname','display_name') or _pick(envelope,'sender_name') or _pick(st,'nickname','sender_name')
    return (
        _timestamp(_pick(obj,'create_time','captured_at','event_time','timestamp')),
        _txt(_pick(obj,'captured_at','time')), _txt(_pick(obj,'room_id','structured.room_id')),
        _txt(_pick(obj,'collector_session_id')),_txt(_pick(obj,'target')),_txt(uid),_txt(nick),
        _int(_pick(user,'user_level','level') or _pick(st,'user_level')),
        _int(_pick(user,'fan_club_level','fan_level') or _pick(st,'fan_club_level')),
        kind,_txt(_pick(obj,'msg_id','message_id')),
        _txt(_pick(st,'message','original_message','comment') or _pick(obj,'message','comment')),
        _txt(_pick(gift,'gift_id','id') or _pick(st,'gift_id')),
        _int(_pick(gift,'quantity','repeat_count') or _pick(st,'quantity')),
        _int(_pick(gift,'diamond_count') or _pick(st,'diamond_count')),
        _txt(_pick(envelope,'envelope_id','id') or _pick(st,'envelope_id'))
    )


def _rows(path):
    opener=gzip.open if path.name.lower().endswith('.gz') else open
    with opener(path,'rb') as f:
        for idx,line in enumerate(f,1):
            if line.strip(): yield idx,line


_session_path = lambda: None


def _wait_while_live():
    return not _STOP.is_set()


def _add_events(count):
    with _LOCK:
        _STATE['events_imported'] += count


def _import_one(db, path, force=False, logical_path=None, source_stamp=None, stage_page=False):
    st = path.stat()
    source = logical_path or path
    size, mtime = source_stamp or (st.st_size, st.st_mtime_ns)
    name = 'live_canonical_page' if stage_page else source.name.lower()
    row = db.execute('SELECT * FROM source_files WHERE path=?', (str(source),)).fetchone()
    if row is not None and not force and row['active_revision'] is not None and row['size_bytes']==size and row['mtime_ns']==mtime:
        return False
    with db:
        db.execute('INSERT INTO source_files(path,kind) VALUES (?,?) ON CONFLICT(path) DO NOTHING',(str(source),name))
        row=db.execute('SELECT * FROM source_files WHERE path=?',(str(source),)).fetchone()
        db.execute('INSERT INTO revisions(file_id,size_bytes,mtime_ns,started_at) VALUES (?,?,?,?)',
                   (row['id'],size,mtime,datetime.now(timezone.utc).isoformat()))
        revision=db.execute('SELECT last_insert_rowid()').fetchone()[0]
    count=0; h=hashlib.sha256()
    insert='''INSERT INTO observations(revision_id,line_no,row_sha256,event_time,captured_at,room_id,
collector_session_id,target,user_id,nickname,user_level,fan_level,event_kind,msg_id,content,
gift_id,gift_quantity,gift_diamonds,envelope_id,parse_state,raw_line)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'''
    try:
        batch=[]
        for i,raw in _rows(path):
            # Check collection activity at batch granularity, not per event.
            if i % 1000 == 1 and not _wait_while_live():
                raise RuntimeError('scan cancelled')
            h.update(raw)
            try:
                obj=json.loads(raw.decode('utf-8-sig'))
                status='parsed'
            except (UnicodeError,ValueError):
                obj={};status='invalid_json'
            vals=_normalize(obj)
            batch.append((revision,i,hashlib.sha256(raw).hexdigest())+vals+(status,raw))
            if len(batch)>=1000:
                with db: db.executemany(insert,batch)
                count+=len(batch);_add_events(len(batch));batch.clear()
                # Slight yielding on large offline scans; no work on capture thread.
                time.sleep(0.001)
        if batch:
            with db: db.executemany(insert,batch)
            count+=len(batch);_add_events(len(batch))
        st2=path.stat()
        if st2.st_size!=st.st_size or st2.st_mtime_ns!=st.st_mtime_ns:
            raise RuntimeError('source changed during import; safe retry required')
        with db:
            db.execute("UPDATE revisions SET completed_at=?,status='complete',records=?,digest_sha256=? WHERE id=?",
                       (datetime.now(timezone.utc).isoformat(),count,h.hexdigest(),revision))
            if stage_page:
                return (revision, size, mtime, row['id'], row['active_revision'])
            db.execute("UPDATE source_files SET active_revision=?,size_bytes=?,mtime_ns=?,status='complete',last_error=NULL WHERE id=?",
                       (revision,size,mtime,row['id']))
        _STATE['files_imported']+=1
        return True
    except BaseException as exc:
        with db:
            db.execute("UPDATE revisions SET status='failed' WHERE id=?",(revision,))
            db.execute("UPDATE source_files SET last_error=? WHERE id=?",(str(exc)[:800],row['id']))
        raise


def _discover(roots,db_file):
    seen=set(); db_root=db_file.parent.resolve()
    for r in roots:
        p=Path(os.path.expandvars(os.path.expanduser(str(r))))
        if not p.is_dir():continue
        for directory,dirs,files in os.walk(p):
            dirs[:]=[d for d in dirs if d.lower() not in ('.git','node_modules','__pycache__','_runtime','_cache')]
            for filename in files:
                if filename.lower() not in ARCHIVE_NAMES:continue
                full=(Path(directory)/filename).resolve()
                if full.parent==db_root or str(full) in seen:continue
                seen.add(str(full)); yield full


def _sync_session(db, folder):
    session_db = folder / 'session.db'
    if not session_db.is_file():
        return
    # Compare metadata per stable rowid block. A late revision only rewrites its block.
    # File paths identify derived blocks; no virtual files are created in the live directory.
    known = {Path(r['path']).name: r for r in db.execute(
        "SELECT * FROM source_files WHERE kind='live_canonical_page' AND active_revision IS NOT NULL")
        if Path(r['path']).parent == folder}
    changes = []
    with TemporaryDirectory() as tmp, closing(sqlite3.connect(session_db.as_uri()+'?mode=ro', uri=True)) as live:
        live.execute('BEGIN')
        if not live.execute("SELECT 1 FROM sqlite_master WHERE name='canonical_events'").fetchone():
            return
        groups = live.execute('SELECT (rowid-1)/512,COUNT(*),MAX(updated_at) FROM canonical_events GROUP BY 1')
        staged = []
        for block, count, updated in groups:
            name = f'.canonical-block-{block}'
            old = known.pop(name, None)
            stamp = (count, -int(float(updated)*1000000))
            if old and (old['size_bytes'],old['mtime_ns']) == stamp:
                continue
            path = Path(tmp)/name
            with path.open('wb') as f:
                for cid, raw in live.execute(
                        'SELECT canonical_id,record_json FROM canonical_events WHERE rowid BETWEEN ? AND ? AND projection_eligible=1 ORDER BY rowid',
                        (block*512+1, (block+1)*512)):
                    if _STOP.is_set():
                        raise RuntimeError('scan cancelled')
                    record = json.loads(raw)
                    record.setdefault('canonical_event_id', cid)
                    f.write((json.dumps(record, ensure_ascii=False, separators=(',', ':'))+'\n').encode())
            staged.append((path, stamp, old['active_revision'] if old else None))
        live.rollback()
        for path, stamp, expected_revision in staged:
            change = _import_one(db, path, logical_path=folder/path.name, source_stamp=stamp, stage_page=True)
            if change:
                if change[-1] != expected_revision:
                    raise RuntimeError('another instance synchronized this session; retry')
                changes.append(change)
    if changes or known:
        db.execute('BEGIN IMMEDIATE')
        with db:
            for revision, size, mtime, file_id, previous in changes:
                cur = db.execute("""UPDATE source_files SET active_revision=?,size_bytes=?,mtime_ns=?,status='complete',last_error=NULL
                                    WHERE id=? AND active_revision IS ?""", (revision,size,mtime,file_id,previous))
                if not cur.rowcount:
                    raise RuntimeError('another instance synchronized this session; retry')
            for row in known.values():
                db.execute('UPDATE source_files SET active_revision=NULL WHERE id=? AND active_revision=?',
                           (row['id'],row['active_revision']))
        _STATE['files_imported'] += len(changes)


def _import_path(cfg, path, force):
    try:
        with closing(_connect(cfg, create=False)) as db:
            db.execute('PRAGMA busy_timeout=30000')
            _import_one(db, path, force)
    except Exception as exc:
        return f'{path}: {exc}'
    return None


def scan(force=False):
    with _LOCK:
        if _STATE['running']: return False
        _STATE.update(running=True,current='',files_checked=0,files_imported=0,
                      events_imported=0,error='',errors=[],paused_for_live=False)
    try:
        cfg=_load_config()
        if not cfg['enabled']: return False
        if not _wait_while_live(): return False
        db=_connect(cfg)
        try:
            roots = cfg['archive_roots']
            fingerprints = {row['path']:(row['size_bytes'],row['mtime_ns']) for row in db.execute(
                'SELECT path,size_bytes,mtime_ns FROM source_files WHERE active_revision IS NOT NULL')}

            def archived_paths():
                for path in _discover(roots, _dbpath(cfg)):
                    if _STOP.is_set():
                        break
                    active = _session_path()
                    if active and Path(active).resolve() in path.parents:
                        continue
                    if not force and str(path) in fingerprints:
                        try:
                            stat = path.stat()
                            if fingerprints[str(path)] == (stat.st_size, stat.st_mtime_ns):
                                _STATE['files_checked'] += 1
                                continue
                        except OSError:
                            pass
                    yield path
            def record_error(detail):
                _STATE['error'] = detail
                if len(_STATE['errors']) < 20:
                    _STATE['errors'].append(detail)
            # Submit one bounded group at a time. Each worker owns its connection.
            from itertools import islice
            paths = archived_paths()
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix='archive-reader') as pool:
                while group := list(islice(paths, 4)):
                    _STATE['current'] = str(group[0])
                    futures = [pool.submit(_import_path, cfg, path, force) for path in group]
                    for future in futures:
                        _STATE['files_checked'] += 1
                        error = future.result()
                        if error:
                            record_error(error)
            active = _session_path()
            if active and not _STOP.is_set():
                folder = Path(active).resolve()
                if any(Path(os.path.expandvars(str(r))).expanduser().resolve() in (folder, *folder.parents) for r in roots):
                    _STATE['current'] = str(folder / 'session.db')
                    _sync_session(db, folder)
            _STATE['last_scan']=datetime.now(timezone.utc).isoformat()
        finally: db.close()
        return True
    except Exception as exc:
        _STATE['error']=str(exc); _STATE['errors'].append(str(exc))
        return False
    finally:
        _STATE.update(running=False,current='',paused_for_live=False)


def start_scan(force=False, automatic=False):
    global _WORKER
    with _LOCK:
        if _STATE['running'] or (_WORKER and _WORKER.is_alive()):return False
        if automatic and _AUTO_SCAN_GUARD():return False
        _WORKER=threading.Thread(target=scan,args=(force,),daemon=True,name='history-db-import')
        _WORKER.start()
        return True


def status():
    cfg=_load_config(); db_path=_dbpath(cfg)
    out={'db_path':str(db_path),'archive_roots':cfg['archive_roots'],
         'enabled':cfg['enabled'],'alerts_enabled':cfg['alerts_enabled'],
         'min_user_level':cfg['min_user_level'],'min_fan_level':cfg['min_fan_level'],
         'exists':db_path.exists(),'files':0,'events':0,
         'worker':dict(_STATE)}
    if db_path.exists():
        db=None
        try:
            db=_connect(cfg,create=False)
            values=db.execute('''SELECT COUNT(*) file_count,
               COALESCE(SUM((SELECT records FROM revisions r WHERE r.id=f.active_revision)),0) event_count
               FROM source_files f WHERE active_revision IS NOT NULL''').fetchone()
            out['files']=values['file_count'];out['events']=values['event_count']
        except sqlite3.Error as exc:out['db_error']=str(exc)
        finally:
            if db: db.close()
    return out


def configure(req):
    if _STATE['running'] or (_WORKER and _WORKER.is_alive()):
        raise ValueError('历史导入中，暂时不能修改设置')
    old=_load_config(); cfg=old.copy()
    roots=req.get('archive_roots',old['archive_roots'])
    if not isinstance(roots,list) or len(roots)>25 or any(not isinstance(x,str) or len(x)>2048 for x in roots):
        raise ValueError('扫描目录无效')
    cfg['archive_roots']=[x.strip() for x in roots if x.strip()]
    p=req.get('db_path',old['db_path'])
    if not isinstance(p,str) or not p.strip() or len(p)>2048:raise ValueError('DB 路径无效')
    cfg['db_path']=p.strip()
    for field in ('enabled','alerts_enabled'):
        if field in req:cfg[field]=bool(req[field])
    for field in ('min_user_level','min_fan_level'):
        if field in req:
            value=req[field]
            if value is None or value=='':cfg[field]=None
            else:
                number=_int(value)
                if number is None or not (0<=number<=100):raise ValueError(field+' must be 0..100')
                cfg[field]=number
    old_db=_dbpath(old);new_db=_dbpath(cfg)
    if old_db!=new_db and old_db.exists():
        # Allow choosing a different *existing* DB. If target is new, copy a
        # consistent SQLite snapshot first, not only the .db file without WAL.
        if not new_db.exists():
            if _ACTIVITY(): raise ValueError('直播期间禁止迁移历史数据库')
            new_db.parent.mkdir(parents=True,exist_ok=True)
            tmp=new_db.with_name(new_db.name+'.moving.tmp')
            src=dst=None
            try:
                src=sqlite3.connect(str(old_db),timeout=30)
                dst=sqlite3.connect(str(tmp),timeout=30)
                src.backup(dst,pages=200,sleep=.05)
                if dst.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise ValueError('历史数据库副本完整性验证失败')
                dst.close();dst=None;src.close();src=None
                os.replace(tmp,new_db)
            finally:
                if dst:dst.close()
                if src:src.close()
                if tmp.exists():tmp.unlink()
    _save_config(cfg)
    return status()


def user_history(uid,target=None,exclude_room=None,limit=16):
    uid=str(uid or '').strip()
    if not uid or len(uid)>150:raise ValueError('请输入有效 TikTok user_id')
    cfg=_load_config();db=_connect(cfg,create=False)
    if db is None: return {'user_id':uid,'history':[],'found':False,'not_initialized':True}
    try:
        # Stable platform room ID, when present, is the grouping unit across
        # Collector restarts. Collector-session fallback is marked as uncertain.
        where=['o.user_id=?',"f.kind IN ('events_clean.jsonl.gz','events_clean.jsonl')"]
        args=[uid]
        if target:
            where.append('o.target=?');args.append(str(target))
        if exclude_room:
            where.append('(o.room_id IS NULL OR o.room_id<>?)');args.append(str(exclude_room))
        lim=max(1,min(300,int(limit)))
        sql=f'''SELECT o.target, o.room_id, COALESCE(NULLIF(o.room_id,''),o.collector_session_id) observed_session,
          MIN(o.event_time) first_seen, MAX(o.event_time) last_seen,
          COUNT(*) observations,
          SUM(CASE WHEN lower(o.event_kind) IN ('join','member','barrage') THEN 1 ELSE 0 END) joins,
          SUM(CASE WHEN lower(o.event_kind) IN ('comment','emote_chat','chat') THEN 1 ELSE 0 END) comments,
          SUM(CASE WHEN lower(o.event_kind)='gift' THEN 1 ELSE 0 END) gifts,
          SUM(CASE WHEN lower(o.event_kind) IN ('envelope','treasure_box','portal_result') THEN 1 ELSE 0 END) treasure_observations,
          MAX(o.user_level) highest_observed_level,
          MAX(o.fan_level) highest_fan_level
          FROM observations o JOIN source_files f ON f.active_revision=o.revision_id
          WHERE {' AND '.join(where)}
          GROUP BY o.target, COALESCE(NULLIF(o.room_id,''),o.collector_session_id)
          ORDER BY last_seen DESC LIMIT ?'''
        rows=[dict(r) for r in db.execute(sql,args+[lim])]
        latest=[]
        if rows:
            # Only a few last comments; historical events remain accessible by
            # ID in the facts table. Do not label last interaction a leave time.
            last=rows[0]
            latest=[dict(r) for r in db.execute('''SELECT o.event_time, o.event_kind, o.content, o.nickname, o.user_level,
                o.gift_id,o.gift_quantity,o.gift_diamonds,o.envelope_id FROM observations o
                JOIN source_files f ON f.active_revision=o.revision_id
                WHERE o.user_id=? AND o.target IS ? AND COALESCE(NULLIF(o.room_id,''),o.collector_session_id) IS ?
                AND f.kind IN ('events_clean.jsonl.gz','events_clean.jsonl')
                ORDER BY o.event_time DESC LIMIT 8''',(uid,last['target'],last['observed_session']))]
        return {'user_id':uid,'found':bool(rows),'history':rows,'last_events':latest,
                'coverage':'已导入来源的覆盖范围，不能证明未记录时用户未到场'}
    finally:db.close()



# Browser-facing pagination: historical facts stay in SQLite; Chrome receives
# only a bounded page, never the full history of an active participant.
_EVENT_GROUPS = {
    'all': None,
    'comment': ('comment', 'chat', 'emote_chat'),
    'gift': ('gift',),
    'treasure_box': ('treasure_box', 'envelope', 'portal_result'),
    'join': ('join', 'member', 'barrage'),
    'like': ('like',),
    'share': ('share',),
    'follow': ('follow',),
    'unknown': ('unknown',),
    'other': ('emote', 'emote_chat', 'tt_system', 'system', 'status'),
}


def user_events(uid, target=None, event_type='all', session=None, cursor=None, limit=40):
    """Indexed keyset pagination over active CLEAN revisions, no event-count scan.

    Original JSON is returned with each page for complete gift/emote/treasure
    details; unknown values remain unknown, never substituted with zero.
    """
    import base64
    uid=str(uid or '').strip()
    if not uid or len(uid)>150: raise ValueError('请输入有效 TikTok user_id')
    if event_type not in _EVENT_GROUPS: raise ValueError('不支持的事件类型')
    lim=max(1,min(80,int(limit)))
    db=_connect(_load_config(),create=False)
    if db is None:
        return {'user_id':uid,'events':[],'next_cursor':None,'not_initialized':True}
    try:
        clauses=['o.user_id=?', "f.kind IN ('events_clean.jsonl.gz','events_clean.jsonl')"]
        args=[uid]
        if target:
            clauses.append('o.target=?');args.append(str(target))
        if session:
            clauses.append("COALESCE(NULLIF(o.room_id,''),o.collector_session_id)=?")
            args.append(str(session))
        kinds=_EVENT_GROUPS[event_type]
        if kinds:
            clauses.append('LOWER(o.event_kind) IN ('+','.join('?' for _ in kinds)+')')
            args.extend(kinds)
        if cursor:
            try:
                decoded=json.loads(base64.urlsafe_b64decode(str(cursor)+'===').decode('utf-8'))
                ts,rid=decoded
                rid=int(rid)
                if len(str(ts))>80 or rid<1:raise ValueError()
            except (ValueError,TypeError,UnicodeError,OverflowError) as exc:
                raise ValueError('分页标记无效') from exc
            clauses.append("(COALESCE(o.event_time,'')<? OR (COALESCE(o.event_time,'')=? AND o.id<?))")
            args.extend([str(ts),str(ts),rid])
        sql=f"""SELECT o.id,o.event_time,o.captured_at,o.room_id,o.collector_session_id,
             o.target,o.event_kind,o.nickname,o.user_level,o.fan_level,o.msg_id,
             o.content,o.gift_id,o.gift_quantity,o.gift_diamonds,o.envelope_id,
             o.parse_state,o.raw_line
             FROM observations o JOIN source_files f ON f.active_revision=o.revision_id
             WHERE {' AND '.join(clauses)}
             ORDER BY COALESCE(o.event_time,'') DESC,o.id DESC LIMIT ?"""
        data=[dict(x) for x in db.execute(sql,args+[lim+1])]
        has_more=len(data)>lim
        data=data[:lim]
        out=[]
        for row in data:
            raw=row.pop('raw_line')
            try:
                rec=json.loads(raw.decode('utf-8-sig'))
                row['record']=rec
            except (UnicodeError,ValueError,AttributeError):
                row['record']=None
                row['raw_preview']=raw[:600].decode('utf-8','replace')
            out.append(row)
        token=None
        if has_more and data:
            last=data[-1]
            payload=json.dumps([last['event_time'] or '',last['id']],separators=(',',':')).encode('utf-8')
            token=base64.urlsafe_b64encode(payload).decode('ascii').rstrip('=')
        return {'user_id':uid,'events':out,'next_cursor':token,'event_type':event_type,
                'has_more':has_more,'coverage':'仅已导入的 CLEAN 归档；历史可能不完整'}
    finally:db.close()

def visit_window(profile, days):
    """Recompute a changed window from day buckets without rereading the archive."""
    buckets=profile.get('visit_day_buckets')
    if buckets is None or profile.get('recent_window_days')==days:
        return profile
    totals=[0,0,0]
    for age,counts in buckets.items():
        if int(age)<days:
            for index,count in enumerate(counts):
                totals[index]+=count
    return dict(profile,recent_window_days=days,
                recent_sessions=totals[0] if profile.get('has_dated_rooms') else None,
                recent_comment_sessions=totals[1],recent_gift_sessions=totals[2])


def member_visit_profile(uid, target=None, exclude_room=None, exclude_collector_session=None,
                         frequent_window_days=30, query_budget_seconds=5):
    """Historical visit facts for the member screen, never writing to the database.

    One record per previously *observed* room/session. Distinct rooms are
    preferred to Collector restarts. Unknown room/session is not invented.
    Gaps are observation gaps, never evidence of an actual departure.
    """
    uid=str(uid or '').strip()
    if not uid or len(uid)>150: raise ValueError('invalid stable user id')
    if target is not None and len(str(target))>256: raise ValueError('target too long')
    frequent_window_days=max(1,min(365,int(frequent_window_days)))
    cfg=_load_config()
    path=_dbpath(cfg)
    if not path.exists():
        return {'user_id':uid,'not_initialized':True,'found':False,'coverage':'unverified'}
    db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=min(3,query_budget_seconds))
    db.row_factory=sqlite3.Row
    deadline=time.monotonic()+max(.01,float(query_budget_seconds))
    db.set_progress_handler(lambda: int(time.monotonic()>deadline),1000)
    if db is None:
        return {'user_id':uid,'not_initialized':True,'found':False,'coverage':'unverified'}
    try:
        clauses=['o.user_id=?',"f.kind IN ('events_clean.jsonl.gz','events_clean.jsonl')"]
        args=[uid]
        if target:
            clauses.append('o.target=?');args.append(str(target))
        if exclude_room:
            clauses.append("(o.room_id IS NULL OR o.room_id<>?)");args.append(str(exclude_room))
        if exclude_collector_session:
            # This is supplementary to room exclusion; a restart of an existing
            # room is excluded by room-id, not treated as an older visit.
            clauses.append("(o.collector_session_id IS NULL OR o.collector_session_id<>?)")
            args.append(str(exclude_collector_session))
        sql=f"""SELECT o.target,o.room_id,
              CASE WHEN NULLIF(o.room_id,'') IS NOT NULL THEN 'room:'||o.room_id ELSE 'file:'||o.revision_id END AS session_key,
              strftime('%Y-%m-%dT%H:%M:%fZ',MIN(julianday(o.event_time))) AS first_seen,
              strftime('%Y-%m-%dT%H:%M:%fZ',MAX(julianday(o.event_time))) AS last_seen,
              strftime('%Y-%m-%dT%H:%M:%fZ',MAX(CASE WHEN LOWER(o.event_kind) IN ('comment','chat','emote_chat') THEN julianday(o.event_time) END)) AS last_comment_at,
              strftime('%Y-%m-%dT%H:%M:%fZ',MAX(CASE WHEN LOWER(o.event_kind)='gift' THEN julianday(o.event_time) END)) AS last_gift_at,
              COUNT(*) AS observations,
              SUM(CASE WHEN LOWER(o.event_kind) IN ('join','member','barrage') THEN 1 ELSE 0 END) AS joins,
              SUM(CASE WHEN LOWER(o.event_kind) IN ('comment','chat','emote_chat') THEN 1 ELSE 0 END) AS comments,
              SUM(CASE WHEN LOWER(o.event_kind)='gift' THEN 1 ELSE 0 END) AS gifts,
              SUM(CASE WHEN LOWER(o.event_kind) IN ('treasure_box','envelope','portal_result') THEN 1 ELSE 0 END) AS treasure_observations
              FROM observations o JOIN source_files f ON f.active_revision=o.revision_id
              WHERE {' AND '.join(clauses)}
              GROUP BY o.target,session_key ORDER BY last_seen DESC"""
        # Existing indexed user_id predicate keeps work proportional to this
        # user's observations, not the whole historical archive.
        session_rows=[dict(r) for r in db.execute(sql,args)]
        now=datetime.now(timezone.utc)
        def parse(s):
            if not s:return None
            try:
                dt=datetime.fromisoformat(str(s).replace('Z','+00:00'))
                return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
            except (ValueError,TypeError,OverflowError):return None
        # A collector restart or an unidentified archive is not a distinct stream.
        rooms=[row for row in session_rows if row['room_id']]
        dated_rooms=[row for row in rooms if parse(row['last_seen']) is not None]
        buckets={}
        for row in dated_rooms:
            for index,key in enumerate(('last_seen','last_comment_at','last_gift_at')):
                when=parse(row[key])
                if when and when<=now:
                    age=(now-when).days
                    if age<365:
                        buckets.setdefault(age,[0,0,0])[index]+=1
        observed=[(parse(row['last_seen']),row) for row in session_rows if parse(row['last_seen'])]
        last=max(observed,key=lambda item:item[0])[1] if observed else None
        first=min((dt for row in session_rows if (dt:=parse(row['first_seen']))),default=None)
        prev=parse(last['last_seen']) if last else None
        days_since=max(0,(now-prev).total_seconds()/86400) if prev else None
        if last and not last['room_id']:
            last={'last_seen':last['last_seen']}
        recent_level=db.execute(f"""SELECT o.user_level,o.fan_level,o.event_time
                FROM observations o JOIN source_files f ON f.active_revision=o.revision_id
                WHERE {' AND '.join(clauses)} AND (o.user_level IS NOT NULL OR o.fan_level IS NOT NULL)
                ORDER BY o.event_time DESC,o.id DESC LIMIT 1""",args).fetchone()
        # This is the most recently *observed* level, NOT highest-ever level.
        comment=db.execute(f"""SELECT o.content,o.event_time FROM observations o JOIN source_files f
                  ON f.active_revision=o.revision_id WHERE {' AND '.join(clauses)}
                  AND LOWER(o.event_kind) IN ('comment','chat','emote_chat')
                  AND o.content IS NOT NULL AND o.content<>'' AND julianday(o.event_time) IS NOT NULL
                  ORDER BY julianday(o.event_time) DESC,o.id DESC LIMIT 1""",args).fetchone()
        return visit_window({'user_id':uid,'found':bool(session_rows),'not_initialized':False,
                'last_visit':last,'past_sessions':len(rooms) if rooms else None,
                'first_observed':first.isoformat() if first else None,
                'visit_day_buckets':buckets,'has_dated_rooms':bool(dated_rooms),
                'latest_comment_at':comment['event_time'] if comment else None,
                'days_since':round(days_since,2) if days_since is not None else None,
                'recent_user_level':recent_level['user_level'] if recent_level else None,
                'recent_fan_level':recent_level['fan_level'] if recent_level else None,
                'latest_comment':str(comment['content'])[:240] if comment else None,
                'coverage':'unverified',
                'coverage_note':'Only imported, readable CLEAN records; lack of events does not prove absence.'},frequent_window_days)
    finally:db.close()


def evaluate_visit(uid, room, target, live_level=None, live_fan_level=None, session=None):
    """Optional alert eligibility with persistent once-per-Collector-session gate."""
    cfg=_load_config()
    if not cfg['alerts_enabled'] or not cfg['enabled']:return {'notify':False,'reason':'disabled'}
    uid=str(uid or '')
    if not uid:return {'notify':False,'reason':'missing_stable_user_id'}
    level=_int(live_level);fan=_int(live_fan_level)
    threshold=cfg['min_user_level'];fthreshold=cfg['min_fan_level']
    eligible=(threshold is not None and level is not None and level>=threshold) or (fthreshold is not None and fan is not None and fan>=fthreshold)
    # On this first integrated version an unknown level does not use a guessed
    # recent level as a substitute for a live level.
    if not eligible:return {'notify':False,'reason':'below_threshold_or_unknown'}
    sid=str(session or room or 'unspecified');db=_connect(cfg)
    try:
        now=datetime.now(timezone.utc).isoformat()
        with db:
            cur=db.execute('INSERT OR IGNORE INTO alert_state(session_id,user_id,notified_at) VALUES (?,?,?)',(sid,uid,now))
        if cur.rowcount==0:return {'notify':False,'reason':'already_notified'}
    finally:db.close()
    try: past=user_history(uid,target=target,exclude_room=room,limit=5)
    except Exception as ex:past={'user_id':uid,'history':[],'error':str(ex)}
    return {'notify':True,'user_id':uid,'live_level':level,'live_fan_level':fan,'history':past,'reason':'level_threshold'}


def _watcher():
    # Scans are deliberately deferred while live. No file parsing inside the
    # TikTok receiver thread; source file writes retain priority.
    while not _STOP.wait(max(30,min(3600,int(_load_config()['scan_interval_seconds'])))):
        cfg=_load_config()
        if cfg['enabled'] and cfg['archive_roots'] :start_scan(automatic=True)


def start_watcher():
    threading.Thread(target=_watcher,daemon=True,name='history-db-watch').start()


def shutdown(): _STOP.set()
