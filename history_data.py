"""Integrated history query module; source archives are read-only."""
from __future__ import annotations
import csv
import gzip
import io
import json
import math
import os
import sys
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timezone, timedelta

VERSION = '1.0.0'
JST = timezone(timedelta(hours=9))
HERE = Path(__file__).resolve().parent


def number(v, default=0):
    try:
        n = int(v)
        return n if abs(n) < 10**15 else default
    except (ValueError, TypeError, OverflowError):
        return default


def obj(v):
    return v if isinstance(v, dict) else {}


def target_key(v):
    return str(v or '').strip().lstrip('@').lower()


def stamp(v):
    try:
        dt = datetime.fromisoformat(str(v).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        ts = dt.timestamp()
        if not math.isfinite(ts):
            raise ValueError('invalid timestamp')
        return ts, dt.astimezone(JST).isoformat(timespec='milliseconds')
    except (ValueError, TypeError, OverflowError, OSError):
        return None, ''


def completed_event_archive(sd: Path):
    """Return the best completed analytical archive for a session.

    v3 canonical projection is preferred. A live plain canonical file means the
    session is still finalizing and must not be included in history yet. Legacy
    sessions fall back to events_clean.jsonl.gz.
    """
    sd = Path(sd)
    canonical_plain = sd / 'events_canonical.jsonl'
    canonical_gz = sd / 'events_canonical.jsonl.gz'
    if canonical_plain.exists():
        return None
    if canonical_gz.is_file():
        return canonical_gz
    clean_plain = sd / 'events_clean.jsonl'
    clean_gz = sd / 'events_clean.jsonl.gz'
    if clean_plain.exists() or not clean_gz.is_file():
        return None
    return clean_gz


def catalog(root, cancelled=None):
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError('数据目录不存在，请填写 Collector 的 data 目录。')
    sessions, warnings = [], []
    for p in root.rglob('session_ai.json'):
        if cancelled is not None and cancelled.is_set():
            raise ValueError('历史读取已取消')
        sd = p.parent
        # The collector removes the plain analytical file only AFTER gzip is
        # fully closed. v3 prefers its canonical archive; legacy uses CLEAN.
        archive = completed_event_archive(sd)
        if archive is None:
            continue
        if not p.resolve().is_relative_to(root) or not archive.resolve().is_relative_to(root):
            continue
        try:
            m = json.loads(p.read_text(encoding='utf-8-sig'))
            s = obj(m.get('session'))
            target = target_key(s.get('target'))
            if not target:
                raise ValueError('缺少直播间账号')
            sid = sd.relative_to(root).as_posix()
            sessions.append({'id': sid, 'target': target, 'started': str(s.get('started_at') or ''),
                             'ended': str(s.get('ended_at') or ''), 'version': str(obj(m.get('collector')).get('version') or ''),
                             'room': str(s.get('room_id') or ''), 'room_ids': s.get('room_ids') or [],
                             'path': str(sd)})
        except Exception as e:
            warnings.append(f'{p.relative_to(root)}: {e}')
    return sessions, warnings


def references(sd, name, key, cancelled=None):
    path = sd / name
    result = {}
    if not path.exists():
        return result
    with path.open(encoding='utf-8-sig') as f:
        for line in f:
            if cancelled is not None and cancelled.is_set():
                raise ValueError('历史读取已取消')
            if not line.strip():
                continue
            row = json.loads(line)
            result[str(row.get(key) or '')] = obj(row.get('p'))
    return result


def normalize(rec, session, users=None, gifts=None):
    if not isinstance(rec, dict):
        raise ValueError('事件不是 JSON 对象')
    compact = 'k' in rec and 'structured' not in rec
    s = obj(rec.get('structured')) or rec
    kind = str(rec.get('kind') or s.get('type') or rec.get('k') or 'unknown')
    if compact:
        kind = str(rec['k'])
        uk, gk = str(rec.get('u') or ''), str(rec.get('g') or '')
        up, gp = (users or {}).get(uk, {}), (gifts or {}).get(gk, {})
        if kind == 'gift' and not gp:
            raise ValueError('旧版礼物缺少引用资料，无法确定价值')
        u = {'user_id': up.get('id'), 'unique_id': up.get('uid'), 'nickname': up.get('n') or up.get('d')}
        g = {'gift_id': gp.get('id') or gk, 'name': gp.get('ja') or gp.get('en') or gp.get('n'),
             'quantity': rec.get('q', 1), 'diamond_count': gp.get('v')}
        try:
            captured = datetime.fromtimestamp(float(rec['t']) / 1000, JST).isoformat()
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            captured = ''
        message = str(rec.get('m') or '')
        emotes = rec.get('e') or []
    else:
        u, g = obj(s.get('user')), obj(s.get('gift'))
        captured = rec.get('captured_at') or rec.get('time') or rec.get('timestamp') or ''
        message = str(s.get('message') or s.get('original_message') or '')
        emotes = s.get('emotes') or []
    ts, display_time = stamp(captured)
    if ts is None:
        raise ValueError('缺少或无效的事件时间')
    uid = str(u.get('user_id') or u.get('id') or '')
    unique = str(u.get('unique_id') or u.get('display_id') or '')
    # Never combine two people merely because they share a nickname.
    user_key = 'id:' + uid if uid else ('handle:' + unique.lower() if unique else '')
    nickname = str(u.get('nickname') or unique or uid or '未知用户')
    gid = str(g.get('gift_id') or g.get('id') or '')
    gift = str(g.get('name_ja') or g.get('name_en') or g.get('name') or g.get('display_name') or gid)
    if kind == 'gift' and g.get('diamond_count', g.get('unit_value')) is None:
        raise ValueError('礼物缺少单价，不能可靠计算价值')
    qty = max(0, number(g.get('quantity', g.get('repeat_count', 1)), 1)) if kind == 'gift' else 0
    unit = max(0, number(g.get('diamond_count', g.get('unit_value'))))
    if kind == 'gift':
        message = f'{gift} × {qty}'
    elif kind in {'comment', 'emote_chat'} and emotes:
        ids = [str(obj(e).get('emote_id') or obj(e).get('id') or '?') for e in emotes]
        message = message + ' [EMOTE: ' + ', '.join(ids) + ']'
    elif kind in {'envelope', 'treasure_box', 'portal_result'}:
        env = obj(s.get('envelope')) or obj(s.get('treasure_box'))
        message = message or ' / '.join(str(x) for x in [env.get('business_kind') or rec.get('bk'), env.get('lifecycle') or rec.get('lc'), obj(s.get('portal_result')).get('message')] if x)
    elif kind == 'status':
        message = ' / '.join(str(x) for x in [s.get('phase'), s.get('reason')] if x)
    room = str(rec.get('room_id') or rec.get('room') or '')
    if not room:
        rooms = session.get('room_ids') or []
        room = str(rooms[0]) if len(rooms) == 1 else (session.get('room') if not rooms else '')
    mid = str(rec.get('msg_id') or s.get('source_msg_id') or (rec.get('id') if compact else '') or '')
    # Unknown room/ID: retain all records. Do not guess identity across sessions.
    identity = json.dumps([room, mid, kind], ensure_ascii=False) if room and mid else None
    return {'ts': ts, 'time': display_time, 'day': display_time[:10], 'kind': kind, 'user_key': user_key,
            'user_id': uid, 'unique_id': unique, 'nickname': nickname, 'gift_id': gid, 'gift': gift,
            'qty': qty, 'value': qty * unit, 'likes': max(0, number(s.get('count', rec.get('c')))) if kind == 'like' else 0,
            'message': message, 'room': room or '', 'msg_id': mid, 'identity': identity}


COLUMNS = ['session', 'line', 'ts', 'time', 'day', 'kind', 'user_key', 'user_id', 'unique_id', 'nickname',
           'gift_id', 'gift', 'qty', 'value', 'likes', 'message', 'room', 'msg_id', 'duplicate', 'raw']
SCHEMA = '''CREATE TABLE events(id INTEGER PRIMARY KEY, session TEXT,line INTEGER,ts REAL,time TEXT,day TEXT,
kind TEXT,user_key TEXT,user_id TEXT,unique_id TEXT,nickname TEXT,gift_id TEXT,gift TEXT,qty INTEGER,value INTEGER,
likes INTEGER,message TEXT,room TEXT,msg_id TEXT,duplicate INTEGER,raw TEXT);
CREATE TABLE seen(identity TEXT PRIMARY KEY);
CREATE INDEX time_idx ON events(ts DESC,id DESC);
CREATE INDEX user_idx ON events(user_key,ts DESC);
CREATE INDEX session_idx ON events(session);
CREATE INDEX gift_idx ON events(gift_id);
CREATE TABLE schema_info(version INTEGER NOT NULL);
INSERT INTO schema_info VALUES (1);
'''


class Store:
    def __init__(self, cache_root=None):
        base = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else HERE
        cache_root = Path(cache_root) if cache_root else base / '_cache' / 'history'
        cache_root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='query_', dir=cache_root)
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.query_lock = threading.Lock()
        self.state = {'phase': 'idle'}
        self.db = None
        self.generation = ''

    def status(self):
        with self.lock:
            return dict(self.state)

    def start(self, root, target):
        with self.lock:
            if self.state.get('phase') == 'loading':
                raise ValueError('正在读取，请等待当前任务完成。')
            self.state = {'phase': 'loading', 'done': 0, 'total': 0, 'rows': 0, 'target': target_key(target)}
        thread = threading.Thread(target=self.build, args=(root, target), daemon=True)
        thread.start()

    def close(self):
        self.cancelled.set()
        with self.query_lock:
            with self.lock:
                loading = self.state.get('phase') == 'loading'
                self.state['phase'] = 'closed'
            if not loading:
                self.temp.cleanup()
                self.db = None

    def build(self, root, target):
        path = Path(self.temp.name) / (secrets.token_hex(8) + '.sqlite')
        conn = None
        try:
            sessions, warnings = catalog(root, self.cancelled)
            sessions = sorted((s for s in sessions if s['target'] == target_key(target)), key=lambda s: (s['started'], s['id']))
            if not sessions:
                raise ValueError('该直播间没有已完成并压缩保存的历史。')
            with self.lock:
                self.state.update(total=len(sessions), phase='loading', target=target_key(target))
            conn = sqlite3.connect(path)
            conn.executescript(SCHEMA)
            rows = invalid = duplicates = loaded = 0
            for index, session in enumerate(sessions):
                if self.cancelled.is_set():
                    raise ValueError('历史页面已关闭，读取已取消')
                sd = Path(session['path'])
                conn.execute('SAVEPOINT session_load')
                local_rows = local_bad = local_dupes = 0
                try:
                    archive = completed_event_archive(sd)
                    if archive is None:
                        raise ValueError('场次仍在写入或分析归档不存在，已跳过')
                    before = archive.stat()
                    tables = []
                    for name, key in [('users.jsonl', 'u'), ('gifts.jsonl', 'g')]:
                        try:
                            tables.append(references(sd, name, key, self.cancelled))
                        except Exception as e:
                            tables.append({})
                            warnings.append(f"{session['id']}/{name}: 引用表不可用（{e}）；自包含记录仍可读取")
                    users, gifts = tables
                    with gzip.open(archive, 'rt', encoding='utf-8-sig') as f:
                        for line_number, line in enumerate(f, 1):
                            if self.cancelled.is_set():
                                raise ValueError('历史页面已关闭，读取已取消')
                            if not line.strip():
                                continue
                            try:
                                rec = json.loads(line)
                                r = normalize(rec, session, users, gifts)
                            except (ValueError, TypeError, OverflowError, AttributeError):
                                local_bad += 1
                                continue
                            duplicate = 0
                            if r['identity']:
                                # Same ID with conflicting payloads is not safe to collapse.
                                semantic = {k:v for k,v in r.items() if k not in {'ts','time','day','identity'}}
                                identity = r['identity'] + json.dumps(semantic,sort_keys=True,ensure_ascii=False)
                                duplicate = int(conn.execute('INSERT OR IGNORE INTO seen VALUES (?)', (identity,)).rowcount == 0)
                            r.update(session=session['id'], line=line_number, duplicate=duplicate, raw=line.strip())
                            conn.execute('INSERT INTO events (' + ','.join(COLUMNS) + ') VALUES (' + ','.join('?' for _ in COLUMNS) + ')', [r[k] for k in COLUMNS])
                            local_rows += 1
                            local_dupes += duplicate
                            if local_rows % 500 == 0:
                                with self.lock:
                                    self.state.update(rows=rows + local_rows)
                                time.sleep(.005)
                    after = archive.stat()
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or completed_event_archive(sd) != archive:
                        raise ValueError('读取期间源文件变化，请稍后刷新')
                    conn.execute('RELEASE session_load')
                    conn.commit()
                    rows += local_rows
                    invalid += local_bad
                    duplicates += local_dupes
                    loaded += 1
                    if local_bad:
                        warnings.append(f"{session['id']}: {local_bad} 条无效/不支持记录未计入")
                except Exception as e:
                    conn.execute('ROLLBACK TO session_load')
                    conn.execute('RELEASE session_load')
                    warnings.append(f"{session['id']}: 整场未计入（{e}）")
                with self.lock:
                    self.state.update(done=index + 1, rows=rows)
                time.sleep(.01)
            if not loaded:
                warnings.append('没有可计入的场次；当前统计为空，请查看以上兼容性或文件完整性提示。')
            conn.commit()
            conn.close()
            conn = None
            with self.query_lock:
                if self.cancelled.is_set():
                    raise ValueError('历史页面已关闭，读取已取消')
                old = self.db
                self.db = path
                self.generation = secrets.token_hex(8)
                with self.lock:
                    self.state.update(phase='ready', rows=rows, invalid=invalid, duplicates=duplicates, loaded=loaded,
                                      warnings=warnings, generation=self.generation, root=str(Path(root).resolve()))
                if old:
                    old.unlink(missing_ok=True)
        except Exception as e:
            with self.lock:
                self.state.update(phase='error', error=str(e))
        finally:
            if conn is not None:
                conn.close()
            if path != self.db:
                path.unlink(missing_ok=True)
            if self.cancelled.is_set():
                self.temp.cleanup()

    def connect(self):
        if self.status().get('phase') != 'ready' or not self.db:
            raise ValueError('请先读取一个直播间的历史。')
        conn = sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        conn.set_progress_handler(lambda: int(self.cancelled.is_set()), 1000)
        return conn

    def where(self, q):
        parts, args = [], []
        if q.get('dedup', '1') != '0':
            parts.append('duplicate=0')
        for key in ('session', 'kind', 'user_key', 'gift_id'):
            if q.get(key):
                parts.append(key + '=?')
                args.append(q[key])
        for key, op, extra in [('from', '>=', 0), ('to', '<', 86400)]:
            if q.get(key):
                dt = datetime.strptime(q[key], '%Y-%m-%d').replace(tzinfo=JST)
                parts.append('ts' + op + '?')
                args.append(dt.timestamp() + extra)
        if q.get('from') and q.get('to') and q['from'] > q['to']:
            raise ValueError('开始日期不能晚于结束日期。')
        if q.get('q'):
            parts.append("instr(lower(nickname || ' ' || unique_id || ' ' || user_id || ' ' || message || ' ' || gift),?)>0")
            args.append(q['q'].lower())
        return ' WHERE ' + ' AND '.join(parts) if parts else '', args

    def query(self, q, export=False):
        with self.query_lock:
            conn = self.connect()
            try:
                if q.get('generation') and q['generation'] != self.generation:
                    raise ValueError('历史已刷新，请重新筛选。')
                where, args = self.where(q)
                summary = dict(conn.execute("SELECT count(*) events,count(DISTINCT session) sessions,count(DISTINCT nullif(user_key,'')) users,coalesce(sum(kind IN ('comment','emote_chat')),0) comments,coalesce(sum(qty),0) gift_quantity,coalesce(sum(value),0) gift_value,coalesce(sum(likes),0) likes FROM events" + where, args).fetchone())
                view = q.get('view', 'events')
                if view == 'events':
                    sql = 'SELECT id,time,kind,nickname,user_id,unique_id,user_key,message,gift_id,gift,qty,value,session,room,msg_id,duplicate,line FROM events' + where
                    order = ' ORDER BY ts DESC,id DESC'
                else:
                    groups = {'users': ('user_key', "user_key,min(nickname) nickname,min(user_id) user_id,min(unique_id) unique_id"),
                              'gifts': ("CASE WHEN gift_id<>'' THEN 'id:'||gift_id ELSE 'name:'||gift END", 'min(gift_id) gift_id,min(gift) gift'), 'days': ('day', 'day'), 'sessions': ('session', 'session')}
                    if view not in groups:
                        raise ValueError('未知视图')
                    group, fields = groups[view]
                    if view == 'users':
                        where += (' AND ' if where else ' WHERE ') + "user_key<>''"
                    if view == 'gifts':
                        where += (' AND ' if where else ' WHERE ') + "kind='gift'"
                    sql = 'SELECT ' + fields + ",count(*) events,sum(kind IN ('comment','emote_chat')) comments,sum(qty) gift_quantity,sum(value) gift_value,sum(likes) likes,count(DISTINCT session) sessions FROM events" + where + ' GROUP BY ' + group
                    order = ' ORDER BY gift_value DESC,events DESC,' + group if view in {'users','gifts'} else ' ORDER BY ' + group + ' DESC'
                total = conn.execute('SELECT count(*) FROM (' + sql + ')', args).fetchone()[0]
                page = max(0, number(q.get('page')))
                page = min(page, max(0, (total-1)//100))
                # Only 100 rendered rows; filtering/aggregation always covers the full archive.
                rows = [dict(r) for r in conn.execute(sql + order + ' LIMIT 100 OFFSET ?', args + [page * 100])]
                return {'summary': summary, 'rows': rows, 'total': total, 'page': page, 'generation': self.generation}
            finally:
                conn.close()

    def detail(self, event_id, generation=None):
        with self.query_lock:
            conn = self.connect()
            try:
                if generation and generation != self.generation:
                    raise ValueError('历史已刷新，请重新筛选。')
                row = conn.execute('SELECT session,line,duplicate,raw FROM events WHERE id=?', (number(event_id),)).fetchone()
                if row is None:
                    raise ValueError('事件不存在')
                out = dict(row)
                out['record'] = json.loads(out.pop('raw'))
                return out
            finally:
                conn.close()

    def csv_chunks(self, q):
        # Stream every matching event, not merely the 100 visible rows.
        with self.query_lock:
            conn = self.connect()
            try:
                if q.get('generation') and q['generation'] != self.generation:
                    raise ValueError('历史已刷新，请重新筛选。')
                where, args = self.where(q)
                cols = ['time','kind','user_id','unique_id','nickname','message','gift_id','gift','qty','value','session','room','msg_id','duplicate','line']
                yield '\ufeff'.encode('utf-8')
                stream = io.StringIO(newline='')
                writer = csv.writer(stream)
                writer.writerow(cols)
                yield stream.getvalue().encode('utf-8')
                for row in conn.execute('SELECT ' + ','.join(cols) + ' FROM events' + where + ' ORDER BY ts DESC,id DESC', args):
                    if self.cancelled.is_set():
                        break
                    stream.seek(0)
                    stream.truncate(0)
                    # Prevent spreadsheet formula interpretation of untrusted nicknames/comments.
                    writer.writerow(["'" + v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v for v in row])
                    yield stream.getvalue().encode('utf-8')
            finally:
                conn.close()
