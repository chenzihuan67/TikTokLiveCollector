"""Offline audience overview and on-demand, full-history per-UID report.

This is a derived/read-only consumer of the existing history_database observations.
No TikTok access, no capture changes, and no archived source modifications.
Global snapshot generation is offline, non-live, resumable-at-user granularity and
published atomically. Per-user reports read ALL active imported history for a UID.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta, timezone
import os
import multiprocessing
from collections import deque
from concurrent.futures import ProcessPoolExecutor
import base64
import hashlib
import json
import sqlite3
import threading
import time

import history_database as history

# Japan has no DST; fixed UTC+09:00 works without tzdata on Windows embeddable Python.
JST = timezone(timedelta(hours=9), name='JST')
_KINDS = {'comment': ('comment', 'chat', 'emote_chat'), 'gift': ('gift',),
          'like': ('like',), 'join': ('join', 'member', 'barrage'),
          'share': ('share',), 'follow': ('follow',),
          'treasure': ('treasure_box', 'envelope', 'portal_result')}
_STATE = {'running': False, 'processed': 0, 'total': 0, 'current': '',
          'error': '', 'last_success': None, 'paused_for_live': False,
          'pause_reason': '', 'resume_count': 0, 'staged_users': 0, 'phase': 'idle'}
_LOCK = threading.Lock()
_WORKER = None
_STOP = threading.Event()
_JOB_FORMAT = 'v2:'


def _now():
    return datetime.now(timezone.utc).isoformat()


def _dt(v):
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace('Z', '+00:00'))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(JST)
    except (ValueError, OverflowError, TypeError):
        return None


def _number(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        n = int(v)
        return n if n >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _source_plan(db):
    """Select canonical streams first, otherwise CLEAN streams.

    A canonical archive at the session root covers its own CLEAN file and the
    child auth/anon/direct source archives. A separate session with only CLEAN
    remains eligible. Active revisions only; no deleted/failed revisions.
    """
    files = [dict(r) for r in db.execute('''SELECT id,path,kind,active_revision,mtime_ns
             FROM source_files WHERE active_revision IS NOT NULL AND
             kind IN ('live_canonical_page','events_clean.jsonl.gz','events_clean.jsonl',
                      'events_canonical.jsonl.gz','events_canonical.jsonl')''')]
    preferred = {}
    for row in files:
        key = os.path.normcase(row['path'].removesuffix('.gz'))
        rank = (row['mtime_ns'], row['kind'].endswith('.gz'), row['id'])
        if key not in preferred or rank > preferred[key][0]:
            preferred[key] = (rank, row)
    files = [row for _, row in preferred.values()]
    final_roots = {os.path.normcase(os.path.dirname(r['path'])) for r in files
                   if r['kind'].startswith('events_canonical.')}
    files = [r for r in files if r['kind'] != 'live_canonical_page' or
             os.path.normcase(os.path.dirname(r['path'])) not in final_roots]
    canonical = [r for r in files if 'canonical' in r['kind']]
    roots = {r['path'].replace('\\', '/').lower().rpartition('/')[0] for r in canonical}
    accepted = {}
    for r in files:
        path = str(r['path']).replace('\\', '/').lower()
        if 'canonical' in r['kind']:
            accepted[r['active_revision']] = 'canonical'
        else:
            parent, sep, _ = path.rpartition('/')
            while sep and parent not in roots:
                parent, sep, _ = parent.rpartition('/')
            if not sep:
                accepted[r['active_revision']] = 'clean-fallback'
    digest = hashlib.sha256(json.dumps([datetime.now(JST).date().isoformat(), sorted(accepted.items())], separators=(',', ':')).encode()).hexdigest()
    return accepted, digest


def _reader():
    path = history._dbpath(history._load_config())
    if not path.exists():
        return None
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    db.execute('PRAGMA busy_timeout=2000')
    return db


def _parse(row):
    try:
        value = json.loads(row['raw_line'].decode('utf-8-sig'))
        return value if isinstance(value, dict) else {}
    except (ValueError, UnicodeError, AttributeError):
        return {}


def _ident(row, record, source):
    room = str(row['room_id'] or row['collector_session_id'] or '')
    kind = (row['event_kind'] or '').lower()
    # Canonical event identity is published by the existing merge engine.
    cid = record.get('canonical_event_id') if source == 'canonical' else None
    if cid:
        return ('canonical', row['target'] or '', room, str(cid))
    msg = row['msg_id']
    if msg and str(msg).strip():
        return ('message', row['target'] or '', room, kind, str(msg))
    # Never merge legitimate same-second gifts/likes without an identity.
    return ('source', row['revision_id'], row['line_no'])


def _row_iter(db, uid, allowed, snapshot_target=None):
    """Indexed by user_id. A query never scans the full archive or all users."""
    sql = '''SELECT id,revision_id,line_no,event_time,captured_at,room_id,
         collector_session_id,target,user_id,nickname,user_level,fan_level,
         event_kind,msg_id,content,gift_id,gift_quantity,gift_diamonds,
         envelope_id,parse_state,raw_line
         FROM observations WHERE user_id=?'''
    args = (uid,)
    if snapshot_target is not None:
        sql += " AND COALESCE(target,'')=?"
        args += (snapshot_target,)
    sql += ' ORDER BY event_time,id'
    seen = set()
    for row in db.execute(sql, args):
        source = allowed.get(row['revision_id'])
        if not source:
            continue
        raw = _parse(row)
        key = _ident(row, raw, source)
        if key in seen:
            yield None
            continue
        seen.add(key)
        yield (row, raw, source)


def _room_key(row):
    if row['room_id']:
        return 'room:' + str(row['room_id'])
    if row['collector_session_id']:
        return 'collector:' + str(row['collector_session_id'])
    return None


def _increment(stats, kind, qty=None, value=None):
    stats['events'] += 1
    if kind in _KINDS['comment']:
        stats['comments'] += 1
    elif kind == 'gift':
        stats['gift_events'] += 1
        if qty is not None:
            stats['gift_qty'] += qty
        else:
            stats['unquantified_gifts'] += 1
        if value is not None:
            stats['gift_value'] += value
        else:
            stats['unpriced_gifts'] += 1
    elif kind == 'like' and qty is not None:
        stats['like_delta'] += qty
    elif kind in _KINDS['join']:
        stats['joins'] += 1
    elif kind == 'share':
        stats['shares'] += 1
    elif kind == 'follow':
        stats['follows'] += 1


def _bucket():
    return dict(events=0, comments=0, gift_events=0, gift_qty=0,
                gift_value=0, like_delta=0, joins=0, shares=0, follows=0,
                unpriced_gifts=0, unquantified_gifts=0)


def _analyse(db, uid, allowed, target=None, now=None, *, snapshot=False):
    """One complete report, calculated from all active canonical/eligible CLEAN facts.

    No event count limit, no 15-room limit and no raw event payload in the JSON
    report. Raw evidence remains available through the events/detail API.
    """
    uid = str(uid or '').strip()
    if not uid or len(uid) > 150:
        raise ValueError('无效的稳定 UID')
    now = (now or datetime.now(JST)).astimezone(JST)
    stats = _bucket()
    names = {}
    handles = {}
    levels = {'user': [], 'fan': []}
    current = {'nickname': None, 'handle': None, 'user_level': None,
               'fan_level': None, 'fan_name': None, 'avatar': None}
    recent_ts = {k: None for k in current}
    highest = {'user': None, 'fan': None}
    types = Counter()
    daily, sessions, gifts = {}, {}, {}
    last_comments = []
    gifts_with_source_date = 0
    total_dupes = 0
    min_time, max_time = None, None
    target_values = set()
    observed_room_keys = set()
    observed_days = set()
    early_comments = 0
    recent = _bucket()
    for result in _row_iter(db, uid, allowed, target if snapshot else None):
        if result is None:
            total_dupes += 1
            continue
        row, rec, source = result
        if not snapshot and target and str(row['target'] or '').lower() != str(target).lower():
            continue
        st = rec.get('structured') if isinstance(rec.get('structured'), dict) else {}
        user = st.get('user') if isinstance(st.get('user'), dict) else {}
        gift = st.get('gift') if isinstance(st.get('gift'), dict) else {}
        kind = str(row['event_kind'] or 'unknown').lower()
        when = _dt(row['event_time']) or _dt(row['captured_at'])
        tm = when.isoformat() if when else None
        day = when.date().isoformat() if when else 'unknown'
        room = _room_key(row)
        if when:
            min_time = min(min_time, when) if min_time else when
            max_time = max(max_time, when) if max_time else when
            observed_days.add(day)
        if room:
            observed_room_keys.add((str(row['target'] or ''), room))
        target_values.add(str(row['target'] or ''))
        # Read original historical snapshots; never replace older identities.
        for key, value, mapping in (
            ('nickname', user.get('nickname') or row['nickname'], names),
            ('handle', user.get('unique_id') or user.get('display_id'), handles),
        ):
            if value is not None and str(value).strip():
                value = str(value)
                a = mapping.setdefault(value, {'value': value, 'first': tm, 'last': tm,
                                               'observations': 0, '_seen_rooms': set()})
                a['observations'] += 1
                if room and not snapshot:
                    a['_seen_rooms'].add((str(row['target'] or ''), room))
                if tm:
                    a['first'] = min(a['first'] or tm, tm)
                    a['last'] = max(a['last'] or tm, tm)
                    if recent_ts[key] is None or tm >= recent_ts[key]:
                        current[key] = value
                        recent_ts[key] = tm
        for key, typ in (('user_level', 'user'), ('fan_level', 'fan')):
            value = _number(user.get('user_level') if typ == 'user' else user.get('fan_club_level'))
            if value is None:
                value = _number(row[key])
            if value is not None:
                highest[typ] = max(highest[typ] or 0, value)
                if tm and (recent_ts[key] is None or tm >= recent_ts[key]):
                    current[key] = value
                    recent_ts[key] = tm
                # Change-point display is much more useful than 300 identical Lv32 rows.
                track = levels[typ]
                if not track or track[-1]['level'] != value:
                    track.append({'time': tm, 'level': value, 'nickname': current['nickname']})
        for key, val in (('fan_name', user.get('fan_club_name')),
                         ('avatar', user.get('avatar_url') or user.get('avatar_thumb'))):
            if val and tm and (recent_ts[key] is None or tm >= recent_ts[key]):
                current[key] = str(val)
                recent_ts[key] = tm
        qty = _number(row['gift_quantity']) if kind == 'gift' else None
        unit = _number(row['gift_diamonds']) if kind == 'gift' else None
        # A canonical event explicitly excluded from the business projection is
        # visible in the audit trail, but MUST NOT add monetary value.
        value = qty * unit if qty is not None and unit is not None and rec.get('projection_eligible', True) else None
        if kind == 'gift' and rec.get('projection_eligible') is False:
            qty = None
            value = None
        like_count = _number(st.get('count')) if kind == 'like' else None
        _increment(stats, kind, qty if kind == 'gift' else like_count, value)
        if snapshot:
            if when and value is not None and 0 <= (now.date() - when.date()).days < 30:
                recent['gift_value'] += value
            continue
        if kind=='gift':
            original_time=_dt(history._timestamp(rec.get('create_time') or rec.get('event_time')))
            if original_time and original_time.date().isoformat()==day:gifts_with_source_date+=1
        types[kind] += 1
        if day != 'unknown':
            d = daily.setdefault(day, _bucket())
            _increment(d, kind, qty if kind == 'gift' else like_count, value)
        if room:
            key = (str(row['target'] or ''), room)
            s = sessions.setdefault(key, dict(_bucket(), target=key[0], session=room,
                         room_id=row['room_id'], first=None, last=None,
                         first_nickname=None, last_nickname=None, latest_level=None))
            _increment(s, kind, qty if kind == 'gift' else like_count, value)
            if tm:
                if not s['first'] or tm < s['first']:
                    s['first'] = tm
                    s['first_nickname'] = row['nickname']
                if not s['last'] or tm >= s['last']:
                    s['last'] = tm
                    s['last_nickname'] = row['nickname']
                    s['latest_level'] = current['user_level']
        if kind == 'gift':
            gid = str(row['gift_id'] or gift.get('gift_id') or gift.get('id') or 'unknown')
            g = gifts.setdefault(gid, {'gift_id': gid, 'name': None, 'name_ja': None,
                'events': 0, 'quantity': 0, 'value': 0, 'unpriced': 0})
            g['events'] += 1
            g['quantity'] += qty or 0
            g['value'] += value or 0
            g['unpriced'] += int(value is None)
            g['name'] = gift.get('name_en') or gift.get('name') or g['name']
            g['name_ja'] = gift.get('name_ja') or g['name_ja']
        if kind in _KINDS['comment']:
            message = row['content'] or st.get('original_message') or st.get('message')
            if message:
                last_comments.append({'time': tm, 'text': str(message), 'event_id': row['id']})
                if len(last_comments) > 30:
                    last_comments.pop(0)
    if snapshot:
        return {'found': bool(stats['events']), 'current': current,
                'first_seen': min_time.isoformat() if min_time else None,
                'last_seen': max_time.isoformat() if max_time else None,
                'stats': {**stats, 'sessions': len(observed_room_keys),
                          'active_days': len(observed_days)},
                'last_30_days': recent, 'names': list(names.values()),
                'handles': list(handles.values())}
    if not sum(types.values()):
        return {'uid': uid, 'found': False, 'target': target, 'coverage': '已导入历史不完整时不能推断首次访问或从未参与'}
    for mapping in (names, handles):
        for val in mapping.values():
            val['sessions'] = len(val.pop('_seen_rooms'))
    last_comments.sort(key=lambda v: v['time'] or '', reverse=True)
    session_list = sorted(sessions.values(), key=lambda x: x['last'] or '', reverse=True)
    daily_list = [{'day': day, **values} for day, values in sorted(daily.items())]
    gift_list = sorted(gifts.values(), key=lambda g: (-g['value'], -g['quantity'], g['gift_id']))
    previous = _bucket()
    seven = _bucket()
    for item in daily_list:
        day = datetime.fromisoformat(item['day']).date()
        age = (now.date() - day).days
        if 0 <= age < 7:
            for k in seven: seven[k] += item[k]
        if 0 <= age < 30:
            for k in recent: recent[k] += item[k]
        elif 30 <= age < 60:
            for k in previous: previous[k] += item[k]
    room_names = [v for v in observed_room_keys if v[1].startswith('room:')]
    return {
        'uid': uid, 'target': target, 'found': True,
        'current': current, 'first_seen': min_time.isoformat() if min_time else None,
        'last_seen': max_time.isoformat() if max_time else None,
        'stats': {**stats, 'sessions': len(observed_room_keys),
                  'verified_room_sessions': len(room_names), 'active_days': len(observed_days),
                  'gift_types': len(gifts),'gifts_with_source_date':gifts_with_source_date},
        'last_7_days': seven, 'last_30_days': recent, 'previous_30_days': previous,
        'names': sorted(names.values(), key=lambda n: n['first'] or ''),
        'handles': sorted(handles.values(), key=lambda n: n['first'] or ''),
        'levels': levels, 'highest_level': highest,
        'gift_types': gift_list, 'recent_comments': last_comments,
        'event_types': dict(types), 'sessions': session_list, 'daily': daily_list,
        'quality': {'canonical_or_selected_clean_events': sum(types.values()),
                    'strong_identity_duplicates_skipped': total_dupes,
                    'fallback_session_count': len(observed_room_keys)-len(room_names),
                    'targets': sorted(target_values), 'unpriced_gift_events': stats['unpriced_gifts'],
                    'hint': '只有已导入规范事件或无规范归档时的 CLEAN 证据；未记录不代表未参与。礼物价值是事件记录的虚拟币标价合计，非实际到账收入。'},
    }


def full_report(uid, target=None):
    db = _reader()
    if db is None:
        return {'uid': str(uid), 'found': False, 'not_initialized': True}
    try:
        db.execute("BEGIN")
        allowed, sig = _source_plan(db)
        result = _analyse(db, uid, allowed, target=target)
        result['sources_revision_signature'] = sig[:16]
        result['floor_plan_digest']=hashlib.sha256(json.dumps(sorted(allowed)).encode()).hexdigest()
        result['ranking'] = _rank(db, result, target)
        return result
    finally:
        db.close()


def _tables(db):
    db.executescript('''
CREATE TABLE IF NOT EXISTS audience_snapshot_meta(
  id INTEGER PRIMARY KEY CHECK(id=1), published_generation INTEGER,
  source_signature TEXT, published_at TEXT, user_count INTEGER, error TEXT
);
INSERT OR IGNORE INTO audience_snapshot_meta(id) VALUES(1);
CREATE TABLE IF NOT EXISTS audience_snapshot_users(
  generation INTEGER NOT NULL, target TEXT NOT NULL, uid TEXT NOT NULL,
  nickname TEXT, handle TEXT, user_level INTEGER, fan_level INTEGER,
  gift_value INTEGER NOT NULL DEFAULT 0, gift_30 INTEGER NOT NULL DEFAULT 0,
  gift_qty INTEGER NOT NULL DEFAULT 0, unpriced_gifts INTEGER NOT NULL DEFAULT 0,
  gift_events INTEGER NOT NULL DEFAULT 0, comments INTEGER NOT NULL DEFAULT 0,
  likes INTEGER NOT NULL DEFAULT 0, sessions INTEGER NOT NULL DEFAULT 0,
  active_days INTEGER NOT NULL DEFAULT 0, first_seen TEXT, last_seen TEXT,
  events INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(generation,target,uid)
);
CREATE INDEX IF NOT EXISTS audience_rank_value ON audience_snapshot_users(generation,target,gift_value DESC,uid);
CREATE INDEX IF NOT EXISTS audience_rank_30 ON audience_snapshot_users(generation,target,gift_30 DESC,uid);
CREATE INDEX IF NOT EXISTS audience_rank_comments ON audience_snapshot_users(generation,target,comments DESC,uid);
CREATE INDEX IF NOT EXISTS audience_rank_level ON audience_snapshot_users(generation,target,user_level DESC,uid);
CREATE INDEX IF NOT EXISTS audience_rank_fan ON audience_snapshot_users(generation,target,fan_level DESC,uid);
CREATE INDEX IF NOT EXISTS audience_rank_sessions ON audience_snapshot_users(generation,target,sessions DESC,uid);
CREATE INDEX IF NOT EXISTS audience_rank_last ON audience_snapshot_users(generation,target,last_seen DESC,uid);
CREATE TABLE IF NOT EXISTS audience_snapshot_aliases(
  generation INTEGER NOT NULL,target TEXT NOT NULL,uid TEXT NOT NULL,alias TEXT NOT NULL,
  PRIMARY KEY(generation,target,uid,alias)
);
CREATE INDEX IF NOT EXISTS audience_alias_search ON audience_snapshot_aliases(generation,target,alias);
CREATE TABLE IF NOT EXISTS audience_snapshot_plan(
 id INTEGER PRIMARY KEY CHECK(id=1), generation INTEGER, day TEXT, revisions TEXT
);
CREATE TABLE IF NOT EXISTS audience_snapshot_job(
  id INTEGER PRIMARY KEY CHECK(id=1), generation INTEGER NOT NULL,
  source_signature TEXT NOT NULL, last_uid TEXT, processed INTEGER NOT NULL DEFAULT 0,
  total INTEGER NOT NULL DEFAULT 0, staged_users INTEGER NOT NULL DEFAULT 0,
  started_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
''')
    db.commit()


def _meta(db):
    try:
        return dict(db.execute('SELECT * FROM audience_snapshot_meta WHERE id=1').fetchone())
    except (sqlite3.OperationalError, TypeError):
        return {'published_generation': None, 'source_signature': None,
                'published_at': None, 'user_count': 0}


def _rank(db, report, target):
    if not report.get('found') or not target:
        return None
    meta = _meta(db)
    gen = meta['published_generation']
    if gen is None:
        return None
    uid = report['uid']
    row = db.execute('SELECT * FROM audience_snapshot_users WHERE generation=? AND target=? AND uid=?',
                     (gen, target, uid)).fetchone()
    if not row:
        return {'published_at': meta['published_at'], 'unlisted': True}
    count = db.execute('SELECT COUNT(*) FROM audience_snapshot_users WHERE generation=? AND target=?',
                       (gen, target)).fetchone()[0]
    result = {'published_at': meta['published_at'], 'total_users': count}
    fields = {'gift_value':'gift_value','gift_30':'gift_30', 'comments':'comments',
              'user_level':'user_level','fan_level':'fan_level','sessions':'sessions'}
    for name, col in fields.items():
        if row[col] is None:
            result[name] = None
            continue
        higher = db.execute('SELECT COUNT(*) FROM audience_snapshot_users WHERE generation=? AND target=? AND '+col+'>?',
                            (gen, target, row[col])).fetchone()[0]
        result[name] = {'rank': higher + 1, 'value': row[col]}
    return result


def _pending_job(db):
    try:
        row = db.execute('SELECT * FROM audience_snapshot_job WHERE id=1').fetchone()
        return dict(row) if row is not None else None
    except sqlite3.OperationalError:
        # Older read-only archives do not yet have this derived table.
        return None


def snapshot_in_progress():
    """Used only to defer automatic history rescans, never manual imports."""
    with _LOCK:
        return bool(_STATE['running'])


def _busy_reason():
    if history._STATE['running'] or (history._WORKER and history._WORKER.is_alive()):
        return '历史数据库正在导入或检查归档'
    return ''


def _wait_for_idle():
    """Yield without holding write transactions; resume once live/import is idle."""
    while True:
        if _STOP.is_set():
            raise InterruptedError('统计程序已停止，进度已保存')
        reason = _busy_reason()
        if not reason:
            with _LOCK:
                if _STATE['paused_for_live']:
                    _STATE['resume_count'] += 1
                _STATE['paused_for_live'] = False
                _STATE['pause_reason'] = ''
            return
        with _LOCK:
            _STATE['paused_for_live'] = True
            _STATE['pause_reason'] = reason
        if _STOP.wait(.75):
            raise InterruptedError('统计程序已停止，进度已保存')


def _begin_snapshot_write(db):
    while True:
        try:
            db.execute('BEGIN IMMEDIATE')
            return
        except sqlite3.OperationalError as exc:
            code = getattr(exc, 'sqlite_errorcode', 0) & 255
            if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or not _busy_reason():
                raise
            _wait_for_idle()


def _changed_uids(db, published, allowed):
    row = db.execute('SELECT generation, day, revisions FROM audience_snapshot_plan WHERE id=1').fetchone()
    if not row or row[0] != published or row[1] != datetime.now(JST).date().isoformat():
        return _eligible_uids(db, allowed), None
    before = set(json.loads(row[2]))
    changed = before.symmetric_difference(allowed)
    db.execute('CREATE TEMP TABLE IF NOT EXISTS audience_dirty(uid TEXT PRIMARY KEY)')
    db.execute('DELETE FROM temp.audience_dirty')
    for revision in changed:
        db.execute("""INSERT OR IGNORE INTO temp.audience_dirty SELECT DISTINCT user_id
                      FROM observations WHERE revision_id=? AND user_id IS NOT NULL""", (revision,))
    _prepare_revisions(db, allowed)
    dirty = [r[0] for r in db.execute('SELECT uid FROM temp.audience_dirty ORDER BY uid')
             if r[0] and len(r[0]) <= 150 and r[0] == r[0].strip()]
    db.commit()
    return dirty, published


def _start_or_resume(db, signature, ids, copy_from=None):
    _begin_snapshot_write(db)
    with db:
        if _source_plan(db)[1] != signature:
            return None
        if copy_from is not None and _meta(db)['published_generation'] != copy_from:
            return None
        return _start_or_resume_locked(db, _JOB_FORMAT + signature, ids, copy_from)


def _start_or_resume_locked(db, signature, ids, copy_from=None):
    published = _meta(db)['published_generation']
    job = _pending_job(db)
    if job and job['source_signature'] == signature and job['generation'] != published:
        return job
    # A changed source revision invalidates the unfinished calculation.
    # Published generations are never removed until the replacement is ready.
    db.execute('DELETE FROM audience_snapshot_users WHERE generation<>?', (published or -1,))
    db.execute('DELETE FROM audience_snapshot_aliases WHERE generation<>?', (published or -1,))
    db.execute('DELETE FROM audience_snapshot_job')
    generation = max(int(time.time()*1000), int(published or 0)+1,
                     int(job['generation'] or 0)+1 if job else 0)
    stamp = _now()
    db.execute("""INSERT INTO audience_snapshot_job
                 (id,generation,source_signature,last_uid,processed,total,staged_users,started_at,updated_at)
                 VALUES(1,?,?,NULL,0,?,0,?,?)""",
               (generation,signature,len(ids),stamp,stamp))
    if copy_from is not None:
        for table in ('audience_snapshot_users', 'audience_snapshot_aliases'):
            fields = [r[1] for r in db.execute(f'PRAGMA table_info({table})') if r[1] != 'generation']
            sql = f"INSERT INTO {table} SELECT ?,{','.join(fields)} FROM {table} AS old WHERE generation=? AND NOT EXISTS (SELECT 1 FROM temp.audience_dirty d WHERE d.uid=old.uid)"
            cur = db.execute(sql, (generation, copy_from))
            if table == 'audience_snapshot_users':
                db.execute('UPDATE audience_snapshot_job SET staged_users=? WHERE id=1', (cur.rowcount,))
    return _pending_job(db)


class _JobMoved(Exception):
    """Another instance advanced or published the same job."""


def _require_cursor(db, gen, previous):
    job = _pending_job(db)
    if not job or job['generation'] != gen or job['last_uid'] != previous:
        raise _JobMoved


def _checkpoint(db, gen, previous, last_uid, processed, count, users, aliases):
    _begin_snapshot_write(db)
    with db:
        _require_cursor(db, gen, previous)
        db.executemany("""INSERT OR REPLACE INTO audience_snapshot_users
          (generation,target,uid,nickname,handle,user_level,fan_level,gift_value,gift_30,gift_qty,
           unpriced_gifts,gift_events,comments,likes,sessions,active_days,first_seen,last_seen,events)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", users)
        db.executemany('INSERT OR IGNORE INTO audience_snapshot_aliases VALUES(?,?,?,?)', aliases)
        db.execute("""UPDATE audience_snapshot_job SET last_uid=?,processed=?,
                      staged_users=?,updated_at=? WHERE id=1""",
                   (last_uid,processed,count,_now()))


def _prepare_revisions(db, allowed):
    db.execute('CREATE TEMP TABLE IF NOT EXISTS audience_eligible_revisions(revision_id INTEGER PRIMARY KEY)')
    db.execute('DELETE FROM temp.audience_eligible_revisions')
    db.executemany('INSERT INTO temp.audience_eligible_revisions VALUES(?)', [(r,) for r in allowed])
    db.commit()


def _eligible_uids(db, allowed):
    _prepare_revisions(db, allowed)
    # SQLite may do significant work before yielding its first UID.
    def should_yield():
        return int(_STOP.is_set() or bool(_busy_reason()))
    db.set_progress_handler(should_yield, 2000)
    try:
        return [row[0] for row in db.execute("""
            SELECT DISTINCT o.user_id FROM temp.audience_eligible_revisions e
            CROSS JOIN observations o INDEXED BY db_obs_rev ON o.revision_id=e.revision_id
            WHERE length(o.user_id) BETWEEN 1 AND 150 AND o.user_id=trim(o.user_id)
            ORDER BY o.user_id""") if row[0] == row[0].strip()]
    except sqlite3.OperationalError as exc:
        if str(exc) != 'interrupted':
            raise
        return None
    finally:
        db.set_progress_handler(None, 0)


def snapshot_status():
    db = _reader()
    meta = None
    pending = None
    if db:
        try:
            meta = _meta(db)
            pending = _pending_job(db)
        finally:
            db.close()
    with _LOCK:
        state = dict(_STATE)
    if pending is not None:
        pending['resumable'] = pending['source_signature'].startswith(_JOB_FORMAT)
    return {'snapshot': meta, 'worker': state, 'pending': pending,
            'live_active': bool(history._ACTIVITY())}


def _analyse_batch(db, ids, allowed, as_of, gen):
    results = []
    for uid in ids:
        users, aliases = [], []
        targets = db.execute("""SELECT DISTINCT COALESCE(o.target,'')
            FROM observations o INDEXED BY db_obs_user JOIN temp.audience_eligible_revisions e USING(revision_id)
            WHERE o.user_id=?""", (uid,)).fetchall()
        for target_row in targets:
            target = target_row[0]
            report = _analyse(db, uid, allowed, target=target, now=as_of, snapshot=True)
            if not report['found']:
                continue
            stats = report['stats']
            current = report['current']
            users.append(
                (gen,target,uid,current['nickname'],current['handle'],current['user_level'],
                 current['fan_level'],stats['gift_value'],report['last_30_days']['gift_value'],
                 stats['gift_qty'],stats['unpriced_gifts'],stats['gift_events'],stats['comments'],
                 stats['like_delta'],stats['sessions'],stats['active_days'],report['first_seen'],
                 report['last_seen'],stats['events']))
            alias_set = {entry['value'] for entry in report['names'] + report['handles']}
            aliases.extend((gen,target,uid,alias) for alias in alias_set if alias)

        results.append((uid, users, aliases))
    return results


def _init_reader(path, allowed, as_of, gen):
    global _batch_context
    db = sqlite3.connect(path + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    db.execute('CREATE TEMP TABLE audience_eligible_revisions(revision_id INTEGER PRIMARY KEY)')
    db.executemany('INSERT INTO audience_eligible_revisions VALUES(?)', ((r,) for r in allowed))
    db.commit()
    _batch_context = db, allowed, as_of, gen


def _worker_batch(ids):
    db, allowed, stamp, gen = _batch_context
    return _analyse_batch(db, ids, allowed, stamp, gen)


def _ordered_results(db, ids, allowed, stamp, gen):
    if len(ids) < 512:
        for uid in ids:
            yield from _analyse_batch(db, [uid], allowed, stamp, gen)
        return
    workers = min(8, os.cpu_count() or 1)
    path = history._dbpath(history._load_config()).as_uri()
    batches = iter(ids[i:i+50] for i in range(0, len(ids), 50))
    with ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context('spawn'),
                             initializer=_init_reader, initargs=(path, allowed, stamp, gen)) as pool:
        pending = deque()
        for _ in range(workers):
            batch = next(batches, None)
            if batch:
                pending.append(pool.submit(_worker_batch, batch))
        while pending:
            yield from pending.popleft().result()
            batch = next(batches, None)
            if batch:
                pending.append(pool.submit(_worker_batch, batch))


def _snapshot_worker(force):
    db = None
    try:
        _wait_for_idle()
        db = history._connect(history._load_config(), create=False)
        if db is None:
            raise RuntimeError('请先在历史数据库中导入归档')
        _tables(db)
        while True:
            _wait_for_idle()
            with _LOCK:
                _STATE.update(phase='planning', current='')
            allowed, signature = _source_plan(db)
            meta = _meta(db)
            if not allowed:
                raise RuntimeError('尚未导入可用于统计的 canonical / CLEAN 历史记录')
            if (not force and not _pending_job(db) and signature == meta.get('source_signature')
                    and meta.get('published_generation')):
                return
            ids, copy_from = _changed_uids(db, meta.get("published_generation"), allowed)
            if ids is None:
                continue
            _wait_for_idle()
            job = _start_or_resume(db, signature, ids, copy_from)
            if job is None:
                continue
            gen = job['generation']
            processed = int(job['processed'])
            count = int(job['staged_users'])
            last_uid = saved_uid = job['last_uid']
            as_of = _dt(job['started_at'])
            data_version = db.execute('PRAGMA data_version').fetchone()[0]
            with _LOCK:
                _STATE.update(phase='analysing',processed=processed,total=len(ids),
                              staged_users=count,current='',error='')
            users, aliases = [], []
            restart = False
            start = bisect_right(ids, saved_uid) if saved_uid is not None else 0
            for uid, user_rows, alias_rows in _ordered_results(db, ids[start:], allowed, as_of, gen):
                reason = _busy_reason()
                if (reason or _STOP.is_set()) and saved_uid != last_uid:
                    _checkpoint(db,gen,saved_uid,last_uid,processed,count,users,aliases)
                    saved_uid = last_uid
                    users.clear()
                    aliases.clear()
                _wait_for_idle()
                if reason or processed % 200 == 0:
                    current_version = db.execute('PRAGMA data_version').fetchone()[0]
                    if (reason or current_version != data_version) and _source_plan(db)[1] != signature:
                        restart = True
                        break
                    data_version = current_version
                users.extend(user_rows)
                aliases.extend(alias_rows)
                count += len(user_rows)
                processed += 1
                last_uid = uid
                with _LOCK:
                    _STATE.update(processed=processed,current=uid,staged_users=count)
                if processed % 25 == 0:
                    _checkpoint(db,gen,saved_uid,last_uid,processed,count,users,aliases)
                    saved_uid = last_uid
                    users.clear()
                    aliases.clear()

            if restart:
                continue
            if saved_uid != last_uid:
                _checkpoint(db,gen,saved_uid,last_uid,processed,count,users,aliases)
            _wait_for_idle()
            with _LOCK:
                _STATE['phase'] = 'publishing'
            _begin_snapshot_write(db)
            with db:
                _require_cursor(db, gen, last_uid)
                if _source_plan(db)[1] != signature:
                    continue
                stamp = _now()
                db.execute('INSERT OR REPLACE INTO audience_snapshot_plan VALUES(1,?,?,?)',
                           (gen, as_of.astimezone(JST).date().isoformat(), json.dumps(sorted(allowed))))
                db.execute("""UPDATE audience_snapshot_meta SET published_generation=?,source_signature=?,
                             published_at=?,user_count=?,error=NULL WHERE id=1""",
                             (gen,signature,stamp,count))
                db.execute('DELETE FROM audience_snapshot_job WHERE id=1')
            with _LOCK:
                _STATE['last_success'] = stamp
                _STATE['error'] = ''
            return
    except _JobMoved:
        with _LOCK:
            _STATE['error'] = '另一个采集实例已接手统计，可重新读取进度'
    except InterruptedError as exc:
        # Process shutdown leaves the last committed batch available to resume.
        with _LOCK:
            _STATE['error'] = str(exc)
    except Exception as exc:
        if db:
            try: db.rollback()
            except sqlite3.Error: pass
        with _LOCK:
            _STATE['error'] = str(exc)
    finally:
        if db:
            try: db.close()
            except sqlite3.Error: pass
        with _LOCK:
            _STATE['phase'] = 'idle'
            _STATE['running'] = False
            _STATE['current'] = ''
            _STATE['paused_for_live'] = False
            _STATE['pause_reason'] = ''


def start_snapshot(force=False):
    global _WORKER
    with _LOCK:
        if _STATE['running']:
            return False
        _STATE.update(phase='planning',running=True,processed=0,total=0,current='',error='',paused_for_live=False,
                      pause_reason='',staged_users=0,resume_count=0)
        _WORKER = threading.Thread(target=_snapshot_worker,args=(force,),daemon=True,
                                   name='audience-offline-snapshot')
        _WORKER.start()
        return True


def overview(target='', order='confirmed_floor', direction='desc', page=0, size=50, q='', group='all'):
    allowed_orders = {'gift_value','gift_30','gift_qty','gift_events','comments','likes',
                      'user_level','fan_level','sessions','active_days','last_seen','nickname','uid','mca_coins','mca_days','mca_first','confirmed_floor'}
    if order not in allowed_orders: order = 'gift_value'
    direction = 'ASC' if direction == 'asc' else 'DESC'
    page = min(100000, max(0, int(page)))
    size = min(100, max(10, int(size)))
    q = str(q or '')[:120]
    group = group if group in ('all','gifters','commenters','returning','active','highlevel') else 'all'
    db = _reader()
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='audience_snapshot_users'").fetchone():
        if db is not None:db.close()
        db=sqlite3.connect(':memory:',uri=True)
        db.row_factory=sqlite3.Row
        _tables(db)
    try:
        import mca_history
        db.execute('BEGIN')
        meta=_meta(db)
        gen=meta['published_generation']
        state='absent'
        try:
            path=mca_history.location()
            if path.is_file():
                db.execute("ATTACH DATABASE ? AS mca",(path.as_uri()+'?mode=ro',))
                state='ready' if db.execute("SELECT 1 FROM mca.meta WHERE k='identity_scope_v1'").fetchone() else 'pending'
        except (sqlite3.Error,OSError):
            state='unavailable'
        columns='user_level,fan_level,gift_value,gift_30,gift_qty,unpriced_gifts,gift_events,comments,likes,sessions,active_days,first_seen,last_seen,events'
        join=''
        floor_ready=False
        floor='u.gift_value'
        facts='NULL AS mca_coins,NULL AS mca_days,NULL AS mca_first,NULL AS mca_last'
        extra=''
        if state=='ready':
            join=" LEFT JOIN mca.audience_mca m ON m.identity=u.uid AND m.room=lower(ltrim(u.target,'@'))"
            facts='m.coins AS mca_coins,m.days AS mca_days,m.first_day AS mca_first,m.last_day AS mca_last'
            floor='MAX(COALESCE(u.gift_value,0),COALESCE(m.coins,0))'
            if db.execute("SELECT 1 FROM mca.sqlite_master WHERE name='contribution_proof'").fetchone():
                plan=db.execute("SELECT revisions FROM audience_snapshot_plan WHERE generation=?",(gen,)).fetchone()
                proof_plan=db.execute("SELECT v FROM mca.meta WHERE k='floor_plan'").fetchone()
                if plan and proof_plan and plan[0]==proof_plan[0]:
                    floor_ready=True
                    join+=" LEFT JOIN mca.contribution_proof p ON p.room=m.room AND p.uid=u.uid AND p.collector=u.gift_value AND p.mca=m.coins"
                    floor=f'COALESCE(p.floor,{floor})'
            unknown=','.join('NULL' for _ in columns.split(','))
            extra=f""" UNION ALL SELECT '@'||m.room,m.owner_uid,NULL,m.handle,{unknown},
                m.coins,m.days,m.first_day,m.last_day,m.coins,1 FROM mca.audience_mca m
                WHERE m.owner_uid IS NULL OR NOT EXISTS(SELECT 1 FROM snapshot_keys k
                WHERE k.uid=m.owner_uid AND k.room=m.room)"""
        if gen is None and state!='ready':
            return {'ready':False,'rows':[],'total':0,'snapshot':meta,'mca_state':state,'floor_ready':floor_ready}
        combined=f"""WITH snapshot_keys AS MATERIALIZED (SELECT uid,lower(ltrim(target,'@')) room FROM audience_snapshot_users WHERE generation=:gen), viewers AS (SELECT u.target,u.uid,u.nickname,u.handle,{columns},{facts},{floor} AS confirmed_floor,0 AS ledger_only
            FROM audience_snapshot_users u{join} WHERE u.generation=:gen {extra}) """
        clauses=[]; args={'gen':gen,'limit':size,'skip':size*page}
        if target:
            clauses.append("lower(ltrim(target,'@'))=:room")
            args['room']=mca_history.normalize_room(target)
        if group=='gifters':clauses.append('(gift_events>0 OR mca_coins>0)')
        elif group=='commenters':clauses.append('comments>0')
        elif group=='returning':clauses.append('(sessions>1 OR mca_days>1)')
        elif group=='active':
            args['cutoff']=(datetime.now(JST)-timedelta(days=30)).isoformat()
            clauses.append('(last_seen>=:cutoff OR mca_last>substr(:cutoff,1,10))')
        elif group=='highlevel':clauses.append('user_level>=25')
        if q:
            args['term']='%'+q+'%'
            args['handle']='%'+q.lstrip('@')+'%'
            clauses.append("""(uid LIKE :term OR nickname LIKE :term OR handle LIKE :handle OR
                EXISTS(SELECT 1 FROM audience_snapshot_aliases a WHERE a.generation=:gen AND
                a.target=viewers.target AND a.uid=viewers.uid AND a.alias LIKE :term))""")
        where=(' WHERE '+' AND '.join(clauses)) if clauses else ''
        total=db.execute(combined+'SELECT COUNT(*) FROM viewers'+where,args).fetchone()[0]
        query=combined+'SELECT * FROM viewers'+where+f' ORDER BY {order} {direction} NULLS LAST,target,uid,handle LIMIT :limit OFFSET :skip'
        return {'ready':True,'rows':[dict(r) for r in db.execute(query,args)],'total':total,'page':page,
                'size':size,'direction':direction.lower(),'order':order,'snapshot':meta,'mca_state':state,'floor_ready':floor_ready}
    finally:db.close()


def event_page(uid,target='',kind='all',session='',cursor='',limit=50,q=''):
    """Paginate canonical/eligible CLEAN history by stable event identity.

    The count is never limited to the latest 15 rooms. Distinct original events
    with identical time/type remain distinct unless the platform msg_id matches.
    """
    uid = str(uid or '').strip()
    if not uid or len(uid)>150: raise ValueError('无效 UID')
    if kind not in ('all', *_KINDS.keys()): raise ValueError('无效事件类型')
    lim = min(100,max(10,int(limit)))
    q = str(q or '')[:160]
    db = _reader()
    if not db: return {'events':[],'next_cursor':None}
    try:
        allowed, _ = _source_plan(db)
        if not allowed: return {'events': [],'next_cursor': None,'has_more': False}
        revision_ids = ','.join(str(int(x)) for x in allowed)
        # Resolve duplicate source observations before pagination, not after
        # LIMIT (which previously could return empty/short pages).
        sql = f'''WITH numbered AS (
            SELECT id,
                ROW_NUMBER() OVER (
                    PARTITION BY CASE
                        WHEN TRIM(COALESCE(msg_id,''))<>'' THEN
                            'msg:'||COALESCE(target,'')||CHAR(31)||
                            COALESCE(room_id,collector_session_id,'')||CHAR(31)||
                            LOWER(COALESCE(event_kind,''))||CHAR(31)||msg_id
                        ELSE 'row:'||CAST(id AS TEXT)
                    END ORDER BY id DESC
                ) AS duplicate_no
            FROM observations INDEXED BY db_obs_user
            WHERE user_id=? AND revision_id IN ({revision_ids})
        )
        SELECT o.id,o.revision_id,o.line_no,o.event_time,o.captured_at,
            o.room_id,o.collector_session_id,o.target,o.event_kind,
            o.nickname,o.msg_id,o.content,o.gift_id,o.gift_quantity,
            o.gift_diamonds,o.raw_line
        FROM numbered n JOIN observations o ON o.id=n.id
        WHERE n.duplicate_no=1'''
        args = [uid]
        if target: sql += ' AND o.target=?'; args.append(target)
        if session:
            if session.startswith('room:'): sql += ' AND o.room_id=?';args.append(session[5:])
            elif session.startswith('collector:'): sql += ' AND o.collector_session_id=?'; args.append(session[10:])
        if kind != 'all':
            ks = _KINDS[kind]
            sql += ' AND LOWER(o.event_kind) IN ('+','.join('?' for _ in ks)+')'
            args.extend(ks)
        if q:
            sql += ' AND (o.content LIKE ? OR o.nickname LIKE ? OR o.gift_id LIKE ?)'
            args.extend([f'%{q}%']*3)
        if cursor:
            try:
                t, rid = json.loads(base64.urlsafe_b64decode(str(cursor)+'===').decode())
                rid=int(rid)
            except Exception as exc: raise ValueError('分页游标无效') from exc
            sql += " AND (COALESCE(o.event_time,'')<? OR (COALESCE(o.event_time,'')=? AND o.id<?))"
            args.extend([str(t),str(t),rid])
        sql += " ORDER BY COALESCE(o.event_time,'') DESC,o.id DESC LIMIT ?"
        records = list(db.execute(sql,args+[lim+1]))
        more = len(records)>lim
        rows = []
        for r in records[:lim]:
            rec = _parse(r)
            row={k:r[k] for k in ('id','event_time','room_id','collector_session_id','target',
                                   'event_kind','nickname','msg_id','content','gift_id',
                                   'gift_quantity','gift_diamonds')}
            row['session']=_room_key(r)
            row['source_mode']=allowed[r['revision_id']]
            gift=(rec.get('structured') or {}).get('gift') if isinstance(rec.get('structured'),dict) else {}
            row['gift_name']=gift.get('name') if isinstance(gift,dict) else None
            rows.append(row)
        token=None
        if more and rows:
            last=rows[-1]
            token=base64.urlsafe_b64encode(json.dumps([last['event_time'] or '',last['id']]).encode()).decode().rstrip('=')
        return {'events':rows,'next_cursor':token,'has_more':more,
                'coverage':'事件计数只以已导入 canonical 或 CLEAN 回退为准；相同消息的来源详情可展开'}
    finally: db.close()


def event_detail(event_id):
    try: event_id=int(event_id)
    except (ValueError,TypeError): raise ValueError('无效事件 ID')
    db=_reader()
    if not db: return {'error':'数据库不存在'}
    try:
        row=db.execute('''SELECT o.*,f.path source_path,f.kind source_kind
             FROM observations o JOIN source_files f ON f.active_revision=o.revision_id
             WHERE o.id=?''',(event_id,)).fetchone()
        if not row: raise ValueError('此事件已被历史修订替换或未导入')
        d=dict(row); raw=d.pop('raw_line');d['record']=_parse(row)
        d['row_bytes']=len(raw)
        return d
    finally: db.close()


def start_watcher():
    def watcher():
        # No immediate full scan on startup; after a quiet period, keep the
        # overview refreshed automatically when files have changed.
        while not _STOP.wait(1800):
            if history._STATE['running']:continue
            try:
                db=_reader()
                if not db:continue
                with db:
                    _,sig=_source_plan(db);meta=_meta(db);pending=_pending_job(db)
                db.close()
                if pending or (sig!=meta.get('source_signature') and sig):
                    start_snapshot(force=False)
            except Exception:
                pass
    threading.Thread(target=watcher,daemon=True,name='audience-snapshot-watch').start()


def shutdown():
    _STOP.set()
    worker = _WORKER
    if worker and worker is not threading.current_thread():
        worker.join(timeout=1)
