from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 3

SCHEMA_SQL = r'''
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value_json TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS sources (
  source TEXT PRIMARY KEY,
  role TEXT NOT NULL,
  session_dir TEXT NOT NULL,
  required INTEGER NOT NULL DEFAULT 1,
  first_seen_at TEXT,
  last_seen_at TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS source_events (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,
  source_event_id TEXT NOT NULL,
  correlation_key TEXT NOT NULL,
  strong INTEGER NOT NULL,
  room_id TEXT,
  msg_id TEXT,
  kind TEXT NOT NULL,
  captured_at TEXT,
  create_time TEXT,
  raw_event_class TEXT,
  record_json TEXT NOT NULL,
  inserted_at REAL NOT NULL,
  UNIQUE(source, source_event_id),
  FOREIGN KEY(source) REFERENCES sources(source) ON DELETE CASCADE
) STRICT;
CREATE INDEX IF NOT EXISTS idx_source_events_corr ON source_events(correlation_key);
CREATE INDEX IF NOT EXISTS idx_source_events_msg ON source_events(room_id,msg_id,kind);
CREATE INDEX IF NOT EXISTS idx_source_events_time ON source_events(captured_at);

CREATE TABLE IF NOT EXISTS canonical_events (
  canonical_id TEXT PRIMARY KEY,
  correlation_key TEXT NOT NULL,
  strong INTEGER NOT NULL,
  projection_eligible INTEGER NOT NULL DEFAULT 1,
  room_id TEXT,
  msg_id TEXT,
  kind TEXT NOT NULL,
  captured_at TEXT,
  create_time TEXT,
  sources_json TEXT NOT NULL,
  record_json TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  updated_at REAL NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS idx_canonical_events_corr ON canonical_events(correlation_key);
CREATE INDEX IF NOT EXISTS idx_canonical_events_time ON canonical_events(captured_at);
CREATE INDEX IF NOT EXISTS idx_canonical_events_msg ON canonical_events(room_id,msg_id,kind);

CREATE TABLE IF NOT EXISTS canonical_sources (
  canonical_id TEXT NOT NULL,
  source TEXT NOT NULL,
  source_event_id TEXT NOT NULL,
  PRIMARY KEY(canonical_id,source,source_event_id),
  FOREIGN KEY(canonical_id) REFERENCES canonical_events(canonical_id) ON DELETE CASCADE
) STRICT;

CREATE TABLE IF NOT EXISTS entities (
  entity_type TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  room_id TEXT NOT NULL DEFAULT '',
  state_json TEXT NOT NULL,
  updated_at REAL NOT NULL,
  PRIMARY KEY(entity_type,entity_id,room_id)
) STRICT;

CREATE TABLE IF NOT EXISTS source_connections (
  source TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  state_json TEXT NOT NULL,
  updated_at REAL NOT NULL,
  FOREIGN KEY(source) REFERENCES sources(source) ON DELETE CASCADE
) STRICT;

CREATE TABLE IF NOT EXISTS incidents (
  incident_id INTEGER PRIMARY KEY,
  source TEXT,
  component TEXT NOT NULL,
  severity TEXT NOT NULL,
  code TEXT NOT NULL,
  message TEXT NOT NULL,
  first_seen_at REAL NOT NULL,
  last_seen_at REAL NOT NULL,
  recovered_at REAL,
  active INTEGER NOT NULL DEFAULT 1,
  details_json TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_incidents_active ON incidents(active,severity);

CREATE TABLE IF NOT EXISTS coverage_snapshots (
  id INTEGER PRIMARY KEY,
  captured_at REAL NOT NULL,
  auth_strong INTEGER NOT NULL,
  anon_strong INTEGER NOT NULL,
  common_strong INTEGER NOT NULL,
  match_ratio REAL,
  auth_coverage REAL,
  anon_coverage REAL,
  auth_only INTEGER NOT NULL,
  anon_only INTEGER NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS field_conflicts (
  id INTEGER PRIMARY KEY,
  canonical_id TEXT NOT NULL,
  field_path TEXT NOT NULL,
  left_json TEXT,
  right_json TEXT,
  resolution TEXT,
  sources_json TEXT NOT NULL,
  FOREIGN KEY(canonical_id) REFERENCES canonical_events(canonical_id) ON DELETE CASCADE
) STRICT;

CREATE TABLE IF NOT EXISTS markers (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  started_at REAL,
  stopped_at REAL,
  payload_json TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS canonical_revisions (
  canonical_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  correlation_key TEXT NOT NULL,
  strong INTEGER NOT NULL,
  projection_eligible INTEGER NOT NULL,
  sources_json TEXT NOT NULL,
  record_json TEXT NOT NULL,
  changed_at REAL NOT NULL,
  PRIMARY KEY(canonical_id,revision),
  FOREIGN KEY(canonical_id) REFERENCES canonical_events(canonical_id) ON DELETE CASCADE
) STRICT;
CREATE INDEX IF NOT EXISTS idx_canonical_revisions_changed ON canonical_revisions(changed_at);

CREATE TABLE IF NOT EXISTS quarantine_records (
  id INTEGER PRIMARY KEY,
  source TEXT,
  reason TEXT NOT NULL,
  captured_at REAL NOT NULL,
  raw_sha256 TEXT NOT NULL,
  raw_text TEXT NOT NULL,
  details_json TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_quarantine_source_reason ON quarantine_records(source,reason,captured_at);

CREATE TABLE IF NOT EXISTS incident_acknowledgements (
  incident_id INTEGER PRIMARY KEY,
  acknowledged_at REAL NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  FOREIGN KEY(incident_id) REFERENCES incidents(incident_id) ON DELETE CASCADE
) STRICT;
'''


class SessionStore:
    """Single-writer session database.

    v3 keeps RAW evidence in the source session folders and uses SQLite as the
    durable index/canonical state.  The GUI only reads; this class serialises all
    writes through one RLock so WAL has one application writer.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._batch_depth = 0
        self._orphan_transaction_recoveries = 0
        self._begin_retries = 0
        self._transaction_failures = 0
        # IMPORTANT: v3 owns transaction boundaries explicitly.  The sqlite3 default
        # legacy mode implicitly opens a DEFERRED transaction before DML; mixing that
        # with our explicit BEGIN batch can produce "cannot start a transaction within
        # a transaction" after an exceptional path.  isolation_level=None keeps the
        # connection in SQLite autocommit mode outside explicit batches, exactly as the
        # Python sqlite3 documentation recommends when the application executes BEGIN
        # itself.  All writer methods remain serialized by _lock.
        self.conn = sqlite3.connect(
            str(self.path), timeout=5.0, check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self.conn.execute("INSERT INTO meta(key,value_json) VALUES('schema_version',?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json", (self._j(SCHEMA_VERSION),))
        self.conn.commit()

    @staticmethod
    def _j(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False, separators=(',', ':'), sort_keys=True)

    def _maybe_commit(self) -> None:
        # With isolation_level=None, standalone statements commit atomically by
        # SQLite itself.  During batch() an explicit transaction is active and must
        # remain open until the batch exits.  Keep this helper for call-site
        # compatibility and as a defensive cleanup for an unexpected orphan state.
        if self._batch_depth == 0 and self.conn.in_transaction:
            self.conn.commit()

    def transaction_diagnostics(self) -> dict:
        """Return transaction state without mutating it.

        Exposed to the health panel so transaction recovery is never silently hidden.
        """
        with self._lock:
            return {
                'isolation_level': self.conn.isolation_level,
                'in_transaction': bool(self.conn.in_transaction),
                'batch_depth': int(self._batch_depth),
                'orphan_transaction_recoveries': int(self._orphan_transaction_recoveries),
                'begin_retries': int(self._begin_retries),
                'transaction_failures': int(self._transaction_failures),
            }

    @contextmanager
    def batch(self):
        """Group one receive cycle into one explicit SQLite transaction.

        Invariants:
        * SQLite autocommit is enabled outside this context (isolation_level=None).
        * only one application writer enters here because _lock is held for the full
          context; same-thread nested calls are allowed by the RLock.
        * an orphan transaction at outer entry is *not* accepted as normal.  Because
          source CLEAN/RAW evidence is independently durable and replayable, rolling
          back that orphan is safer than guessing whether its partial writes belong to
          the next batch.  The recovery counter is surfaced as a session incident.
        * commit/rollback failures cannot corrupt _batch_depth; depth is restored in a
          finally block.
        """
        with self._lock:
            outer = self._batch_depth == 0
            began = False
            if outer:
                if self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    finally:
                        self._orphan_transaction_recoveries += 1
                try:
                    self.conn.execute('BEGIN IMMEDIATE')
                    began = True
                except sqlite3.OperationalError as exc:
                    # One defensive retry for a stale/orphan transaction.  In the new
                    # autocommit configuration this path should never be required, but
                    # keeping it makes upgrades from an already-open legacy connection
                    # and future exceptional paths self-healing and observable.
                    if 'within a transaction' in str(exc).lower() and self.conn.in_transaction:
                        self._begin_retries += 1
                        try:
                            self.conn.rollback()
                        finally:
                            self._orphan_transaction_recoveries += 1
                        self.conn.execute('BEGIN IMMEDIATE')
                        began = True
                    else:
                        self._transaction_failures += 1
                        raise
            self._batch_depth += 1
            try:
                yield self
            except BaseException:
                if outer and began and self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        self._transaction_failures += 1
                raise
            else:
                if outer and began and self.conn.in_transaction:
                    try:
                        self.conn.commit()
                    except Exception:
                        self._transaction_failures += 1
                        try:
                            if self.conn.in_transaction:
                                self.conn.rollback()
                        finally:
                            raise
            finally:
                self._batch_depth -= 1
                if self._batch_depth < 0:
                    # This must never happen; recover the bookkeeping so a telemetry
                    # failure cannot cascade into permanent transaction corruption.
                    self._batch_depth = 0
                    self._transaction_failures += 1

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.execute('PRAGMA wal_checkpoint(PASSIVE)')
            except Exception:
                pass
            try:
                self.conn.commit()
            finally:
                self.conn.close()

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock:
            self.conn.execute(
                'INSERT INTO meta(key,value_json) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json',
                (key, self._j(value)),
            )
            self._maybe_commit()

    def register_source(self, source: str, role: str, session_dir: str, required: bool = True, at: str = '') -> None:
        with self._lock:
            self.conn.execute(
                '''INSERT INTO sources(source,role,session_dir,required,first_seen_at,last_seen_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(source) DO UPDATE SET role=excluded.role,session_dir=excluded.session_dir,
                     required=excluded.required,last_seen_at=excluded.last_seen_at''',
                (source, role, session_dir, 1 if required else 0, at or None, at or None),
            )
            self._maybe_commit()

    @staticmethod
    def _source_index_record(rec: dict) -> dict:
        """Return the small source-event index payload stored in SQLite.

        Full per-source CLEAN evidence remains durable in the source session file and
        is replayable. Storing the whole JSON again in SQLite made every additional
        source almost another full copy of the session. The database only needs the
        structured money/entity fields used by invariants; identity/timing already
        have dedicated columns.
        """
        st = rec.get('structured') if isinstance(rec.get('structured'), dict) else {}
        out: dict[str, Any] = {}
        gift = st.get('gift') if isinstance(st.get('gift'), dict) else None
        if gift is not None:
            out['structured'] = {'gift': {
                'gift_id': gift.get('gift_id') or gift.get('id'),
                'quantity': gift.get('quantity') if gift.get('quantity') is not None else gift.get('repeat_count'),
                'diamond_count': gift.get('diamond_count'),
            }}
        env = st.get('envelope') if isinstance(st.get('envelope'), dict) else (st.get('treasure_box') if isinstance(st.get('treasure_box'), dict) else None)
        if env is not None:
            out.setdefault('structured', {})['envelope'] = {
                'envelope_id': env.get('envelope_id'),
                'business_type': env.get('business_type'),
                'lifecycle': env.get('lifecycle'),
                'diamond_count': env.get('diamond_count'),
                'total_spend_coins': env.get('total_spend_coins'),
            }
        return out

    def insert_source_event(self, *, source: str, source_event_id: str, correlation_key: str, strong: bool, rec: dict) -> bool:
        with self._lock:
            cur = self.conn.execute(
                '''INSERT OR IGNORE INTO source_events(
                     source,source_event_id,correlation_key,strong,room_id,msg_id,kind,captured_at,create_time,raw_event_class,record_json,inserted_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                (
                    source, source_event_id, correlation_key, 1 if strong else 0,
                    str(rec.get('room_id') or ''), str(rec.get('msg_id') or ''), str(rec.get('kind') or ''),
                    str(rec.get('captured_at') or ''), str(rec.get('create_time') or ''), str(rec.get('raw_event_class') or ''),
                    self._j(self._source_index_record(rec)), time.time(),
                ),
            )
            self._maybe_commit()
            return bool(cur.rowcount)

    def upsert_canonical(self, *, canonical_id: str, correlation_key: str, strong: bool, projection_eligible: bool, rec: dict, source_refs: list[tuple[str, str]]) -> int:
        """Upsert current canonical truth and archive only superseded revisions.

        Earlier v3 versions stored revision 1 in both canonical_events and
        canonical_revisions, doubling the largest JSON table even when an event never
        changed. v3.3 keeps current truth once; on revision N->N+1 it archives the
        previous current row before replacement. No revision history is lost.
        """
        sources = sorted({s for s, _ in source_refs})
        conflicts = rec.get('conflicts') if isinstance(rec.get('conflicts'), list) else []
        with self._lock:
            row = self.conn.execute(
                """SELECT canonical_id,revision,correlation_key,strong,projection_eligible,sources_json,record_json,updated_at
                   FROM canonical_events WHERE canonical_id=?""", (canonical_id,)
            ).fetchone()
            if row:
                old_revision = int(row['revision'])
                self.conn.execute(
                    """INSERT OR IGNORE INTO canonical_revisions(
                         canonical_id,revision,correlation_key,strong,projection_eligible,sources_json,record_json,changed_at
                       ) VALUES(?,?,?,?,?,?,?,?)""",
                    (canonical_id, old_revision, str(row['correlation_key'] or ''), int(row['strong'] or 0),
                     int(row['projection_eligible'] or 0), str(row['sources_json'] or '[]'),
                     str(row['record_json'] or '{}'), float(row['updated_at'] or time.time())),
                )
                revision = old_revision + 1
            else:
                revision = 1
            rec_db = dict(rec)
            rec_db['canonical_revision'] = revision
            self.conn.execute(
                """INSERT INTO canonical_events(
                     canonical_id,correlation_key,strong,projection_eligible,room_id,msg_id,kind,captured_at,create_time,sources_json,record_json,revision,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(canonical_id) DO UPDATE SET
                     correlation_key=excluded.correlation_key,strong=excluded.strong,projection_eligible=excluded.projection_eligible,
                     room_id=excluded.room_id,msg_id=excluded.msg_id,kind=excluded.kind,captured_at=excluded.captured_at,
                     create_time=excluded.create_time,sources_json=excluded.sources_json,record_json=excluded.record_json,
                     revision=excluded.revision,updated_at=excluded.updated_at""",
                (
                    canonical_id, correlation_key, 1 if strong else 0, 1 if projection_eligible else 0,
                    str(rec.get('room_id') or ''), str(rec.get('msg_id') or ''), str(rec.get('kind') or ''),
                    str(rec.get('captured_at') or ''), str(rec.get('create_time') or ''), self._j(sources), self._j(rec_db), revision, time.time(),
                ),
            )
            self.conn.execute('DELETE FROM canonical_sources WHERE canonical_id=?', (canonical_id,))
            self.conn.executemany(
                'INSERT OR IGNORE INTO canonical_sources(canonical_id,source,source_event_id) VALUES(?,?,?)',
                [(canonical_id, s, eid) for s, eid in source_refs],
            )
            self.conn.execute('DELETE FROM field_conflicts WHERE canonical_id=?', (canonical_id,))
            for c in conflicts:
                if not isinstance(c, dict):
                    continue
                self.conn.execute(
                    """INSERT INTO field_conflicts(canonical_id,field_path,left_json,right_json,resolution,sources_json)
                       VALUES(?,?,?,?,?,?)""",
                    (
                        canonical_id, str(c.get('path') or ''), self._j(c.get('left')), self._j(c.get('right')),
                        str(c.get('resolution') or ''), self._j(c.get('sources') or []),
                    ),
                )
            self._maybe_commit()
            return revision

    def upsert_entity(self, entity_type: str, entity_id: str, room_id: str, state: dict) -> None:
        # Treasure identity is envelope_id. A missing room_id from DIRECT must enrich,
        # not create a second entity row. Other entity types retain their room-scoped key.
        db_room = '' if entity_type == 'treasure_box' else (room_id or '')
        with self._lock:
            self.conn.execute(
                '''INSERT INTO entities(entity_type,entity_id,room_id,state_json,updated_at) VALUES(?,?,?,?,?)
                   ON CONFLICT(entity_type,entity_id,room_id) DO UPDATE SET state_json=excluded.state_json,updated_at=excluded.updated_at''',
                (entity_type, entity_id, db_room, self._j(state), time.time()),
            )
            if entity_type == 'treasure_box':
                self.conn.execute(
                    'DELETE FROM entities WHERE entity_type=? AND entity_id=? AND room_id<>?',
                    (entity_type, entity_id, db_room),
                )
            self._maybe_commit()

    def list_entities(self, entity_type: str | None = None) -> list[dict]:
        """Return current entity states for GUI/live reconciliation.

        Entity rows are the lifecycle-level truth after late multi-source enrichment, so
        callers should prefer them over stale append-only projection rows when showing
        treasure amount/status.
        """
        with self._lock:
            if entity_type:
                rows = self.conn.execute(
                    'SELECT entity_type,entity_id,room_id,state_json,updated_at FROM entities WHERE entity_type=? ORDER BY updated_at',
                    (entity_type,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    'SELECT entity_type,entity_id,room_id,state_json,updated_at FROM entities ORDER BY updated_at'
                ).fetchall()
        out = []
        for row in rows:
            try:
                state = json.loads(row['state_json'] or '{}')
            except Exception:
                state = {}
            if not isinstance(state, dict):
                state = {}
            state = dict(state)
            state.setdefault('entity_type', row['entity_type'])
            state.setdefault('entity_id', row['entity_id'])
            state.setdefault('room_id', row['room_id'])
            state['updated_at_unix'] = row['updated_at']
            out.append(state)
        return out

    def update_connection(self, source: str, state: dict) -> None:
        with self._lock:
            self.conn.execute(
                '''INSERT INTO source_connections(source,state,state_json,updated_at) VALUES(?,?,?,?)
                   ON CONFLICT(source) DO UPDATE SET state=excluded.state,state_json=excluded.state_json,updated_at=excluded.updated_at''',
                (source, str(state.get('state') or state.get('connection_state') or 'unknown'), self._j(state), time.time()),
            )
            self._maybe_commit()

    def raise_incident(self, *, source: str | None, component: str, severity: str, code: str, message: str, details: dict | None = None) -> int:
        now = time.time()
        details = details or {}
        with self._lock:
            row = self.conn.execute(
                '''SELECT incident_id FROM incidents WHERE active=1 AND COALESCE(source,'')=COALESCE(?, '') AND component=? AND code=? ORDER BY incident_id DESC LIMIT 1''',
                (source, component, code),
            ).fetchone()
            if row:
                iid = int(row['incident_id'])
                self.conn.execute('UPDATE incidents SET last_seen_at=?,message=?,severity=?,details_json=? WHERE incident_id=?', (now, message, severity, self._j(details), iid))
            else:
                cur = self.conn.execute(
                    '''INSERT INTO incidents(source,component,severity,code,message,first_seen_at,last_seen_at,active,details_json)
                       VALUES(?,?,?,?,?,?,?,?,?)''',
                    (source, component, severity, code, message, now, now, 1, self._j(details)),
                )
                iid = int(cur.lastrowid)
            self._maybe_commit()
            return iid

    def recover_incident(self, *, source: str | None, component: str, code: str) -> None:
        now = time.time()
        with self._lock:
            self.conn.execute(
                '''UPDATE incidents SET active=0,recovered_at=?,last_seen_at=?
                   WHERE active=1 AND COALESCE(source,'')=COALESCE(?, '') AND component=? AND code=?''',
                (now, now, source, component, code),
            )
            self._maybe_commit()

    def insert_coverage(self, *, auth_strong: int, anon_strong: int, common_strong: int, match_ratio: float | None, auth_coverage: float | None, anon_coverage: float | None, auth_only: int, anon_only: int) -> None:
        with self._lock:
            self.conn.execute(
                '''INSERT INTO coverage_snapshots(captured_at,auth_strong,anon_strong,common_strong,match_ratio,auth_coverage,anon_coverage,auth_only,anon_only)
                   VALUES(?,?,?,?,?,?,?,?,?)''',
                (time.time(), auth_strong, anon_strong, common_strong, match_ratio, auth_coverage, anon_coverage, auth_only, anon_only),
            )
            self._maybe_commit()

    def active_incidents(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute('SELECT * FROM incidents WHERE active=1 ORDER BY severity DESC,first_seen_at').fetchall()
            return [dict(r) for r in rows]

    def all_incidents(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self.conn.execute('SELECT * FROM incidents ORDER BY incident_id DESC LIMIT ?', (int(limit),)).fetchall()
            return [dict(r) for r in rows]

    def quick_check(self) -> str:
        with self._lock:
            row = self.conn.execute('PRAGMA quick_check').fetchone()
            return str(row[0]) if row else 'unknown'


    def gift_accounting(self) -> dict:
        """Return canonical gift count/value and per-source gift count/value.

        This is an independent database-side invariant check used to detect a stale
        live projection after late multi-source enrichment. JSON1 is available in
        supported Python/SQLite builds; callers treat any failure as diagnostic.
        """
        with self._lock:
            can = self.conn.execute(
                """SELECT COUNT(*) AS n,
                          COALESCE(SUM(
                            COALESCE(CAST(json_extract(record_json,'$.structured.gift.quantity') AS INTEGER),1) *
                            COALESCE(CAST(json_extract(record_json,'$.structured.gift.diamond_count') AS INTEGER),0)
                          ),0) AS value
                   FROM canonical_events
                   WHERE projection_eligible=1 AND kind='gift'"""
            ).fetchone()
            out = {'canonical_count': int(can['n'] or 0), 'canonical_value': int(can['value'] or 0), 'sources': {}}
            for source in ('authenticated','anonymous','direct'):
                row = self.conn.execute(
                    """SELECT COUNT(*) AS n,
                              COALESCE(SUM(
                                COALESCE(CAST(json_extract(record_json,'$.structured.gift.quantity') AS INTEGER),1) *
                                COALESCE(CAST(json_extract(record_json,'$.structured.gift.diamond_count') AS INTEGER),0)
                              ),0) AS value
                       FROM source_events WHERE source=? AND kind='gift'""", (source,)
                ).fetchone()
                if row and int(row['n'] or 0):
                    out['sources'][source] = {'count': int(row['n'] or 0), 'value': int(row['value'] or 0)}
            return out

    def insert_quarantine(self, *, source: str | None, reason: str, raw_text: str, raw_sha256: str, details: dict | None = None) -> int:
        with self._lock:
            cur = self.conn.execute(
                '''INSERT INTO quarantine_records(source,reason,captured_at,raw_sha256,raw_text,details_json)
                   VALUES(?,?,?,?,?,?)''',
                (source, str(reason), time.time(), str(raw_sha256), str(raw_text), self._j(details or {})),
            )
            self._maybe_commit()
            return int(cur.lastrowid)

    def projection_records(self) -> list[dict]:
        """Return current projection-eligible canonical truth in deterministic order."""
        with self._lock:
            rows = self.conn.execute(
                '''SELECT record_json FROM canonical_events
                   WHERE projection_eligible=1
                   ORDER BY COALESCE(NULLIF(create_time,''), captured_at), canonical_id'''
            ).fetchall()
            out = []
            for row in rows:
                try:
                    rec = json.loads(row['record_json'])
                    if isinstance(rec, dict):
                        out.append(rec)
                except Exception:
                    continue
            return out

    def acknowledge_incident(self, incident_id: int, note: str = '') -> None:
        with self._lock:
            self.conn.execute(
                '''INSERT INTO incident_acknowledgements(incident_id,acknowledged_at,note) VALUES(?,?,?)
                   ON CONFLICT(incident_id) DO UPDATE SET acknowledged_at=excluded.acknowledged_at,note=excluded.note''',
                (int(incident_id), time.time(), str(note or '')),
            )
            self._maybe_commit()

    def incident_acknowledgements(self) -> dict[int, dict]:
        with self._lock:
            rows = self.conn.execute('SELECT incident_id,acknowledged_at,note FROM incident_acknowledgements').fetchall()
            return {int(r['incident_id']): dict(r) for r in rows}

    def counts(self) -> dict:
        with self._lock:
            out = {}
            for table in ('source_events','canonical_events','canonical_revisions','entities','incidents','field_conflicts','quarantine_records'):
                out[table] = int(self.conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
            out['active_incidents'] = int(self.conn.execute('SELECT COUNT(*) FROM incidents WHERE active=1').fetchone()[0])
            out['projection_events'] = int(self.conn.execute('SELECT COUNT(*) FROM canonical_events WHERE projection_eligible=1').fetchone()[0])
            return out
