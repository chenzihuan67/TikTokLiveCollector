from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from v3_merge import CanonicalMerger, correlation_key, normalized_kind, source_event_id
from v3_store import SessionStore
from evidence_compactor import compact_session_evidence
from atomic_io import atomic_text_write, atomic_json_write


@dataclass
class SourceTail:
    source: str
    session_dir: Path
    clean_path: Path
    offset: int = 0
    archive_complete: bool = False
    lines: int = 0
    invalid: int = 0
    last_line_at: float = 0.0
    backlog_bytes: int = 0


class V3Pipeline:
    """v3 canonical/index pipeline layered on the proven transport collector.

    Transport workers remain independently durable.  This layer only consumes their
    self-contained CLEAN records, correlates sources, writes session.db and emits a
    deterministic canonical projection for the GUI.  A failure here must never stop
    either TikTok connection.
    """

    def __init__(self, master_session_dir: Path, preferred_source: str, expected_sources: list[str]):
        self.master = Path(master_session_dir)
        self.master.mkdir(parents=True, exist_ok=True)
        self.preferred_source = preferred_source
        self.expected_sources = list(dict.fromkeys(expected_sources))
        self.db_path = self.master / 'session.db'
        self.canonical_path = self.master / 'events_canonical.jsonl'
        self.status_path = self.master / 'v3_status.json'
        self.summary_path = self.master / 'v3_summary.json'
        self.generation_path = self.master / 'events_canonical.generation'
        self.store = SessionStore(self.db_path)
        self.merger = CanonicalMerger(preferred_source=preferred_source)
        self.sources: dict[str, SourceTail] = {}
        self._retired_tails: list[SourceTail] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._error = ''
        self._pipeline_error = ''
        self._seen_tx_recoveries = 0
        self._seen_tx_failures = 0
        self._started_at = time.time()
        self._last_coverage_write = 0.0
        self._strong_keys: dict[str, set[str]] = {s: set() for s in self.expected_sources}
        self._strong_seen: dict[str, dict[str, float]] = {s: {} for s in self.expected_sources}
        self._coverage_window_sec = 120.0
        self._coverage_maturity_sec = 4.0
        self._coverage_armed = len(self.expected_sources) <= 1
        self._coverage_started_at = self._started_at if self._coverage_armed else None
        self._preferred_ready_at = self._started_at if len(self.expected_sources) <= 1 else None
        self._source_states: dict[str, dict] = {}
        self._seen_disconnect_counts: dict[str, int] = {}
        self._canonical_emitted: set[str] = set()
        self._canonical_count = 0
        self._projection_count = 0
        self._late_updates = 0
        self._store_errors = 0
        self._projection_gift_count = 0
        self._projection_gift_value = 0
        self._last_accounting = {}
        self._last_accounting_check = 0.0
        self._projection_generation = 0
        self._storage_compaction: dict = {}
        self._projection_rebuild_needed = False
        # Give independent observers a short window to enrich a terminal treasure
        # shell before declaring amount loss. Cross-source arrival order is normal,
        # not a session incident. Final stop/replay forces evaluation immediately.
        self._treasure_amount_grace_sec = 8.0
        self._treasure_amount_pending: dict[str, dict] = {}
        self.store.set_meta('collector_version', '3.17.1')
        self.store.set_meta('schema_version', '4.0')
        self.store.set_meta('preferred_source', preferred_source)
        self.store.set_meta('expected_sources', self.expected_sources)

    def register_source(self, source: str, session_dir: Path, role: str = 'tiktoklive', required: bool = True):
        sd = Path(session_dir)
        pending_state = None
        with self._lock:
            old = self.sources.get(source)
            if old and old.session_dir == sd:
                return
            if old:
                self._retired_tails.append(old)
            self.sources[source] = SourceTail(source, sd, sd / 'events_clean.jsonl')
            self._strong_keys.setdefault(source, set())
            self._strong_seen.setdefault(source, {})
            pending_state = dict(self._source_states.get(source) or {})
        # Persist source before any source_connections row.  v3.1.0 could report the
        # anonymous worker heartbeat in the tiny interval after process launch but
        # before its manifest exposed session_dir.  The FK failure was swallowed by
        # health monitoring, leaving sqlite3's implicit transaction open; the next
        # explicit BEGIN then raised "cannot start a transaction within a transaction".
        self.store.register_source(source, role, str(sd), required=required)
        if pending_state:
            self.store.update_connection(source, pending_state)

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name='v3-canonical-pipeline', daemon=True)
        self._thread.start()

    def stop(self, wait: bool = True):
        self._stop.set()
        if wait and self._thread:
            self._thread.join(timeout=15)
        # Force any one-sided events into the canonical projection before closing.
        try:
            self._drain_all(force=True)
        except Exception as exc:
            self._error = f'{type(exc).__name__}: {exc}'
        try:
            # Final artifact always reflects the latest canonical revisions, including
            # metadata-only late evidence that did not require a live GUI rebuild.
            self._rebuild_projection_from_store()
            self._projection_rebuild_needed = False
        except Exception as exc:
            self._error = self._error or f'projection_finalize: {type(exc).__name__}: {exc}'
            try:
                self.store.raise_incident(source=None, component='projection', severity='bad', code='CANONICAL_PROJECTION_REBUILD_FAILED', message=self._error, details={})
            except Exception:
                self._store_errors += 1
        try:
            self._evaluate_accounting(time.time() + 6.0)
        except Exception:
            pass
        try:
            self._export_canonical_human()
            self.store.recover_incident(source=None, component='export', code='CANONICAL_EXPORT_FAILED')
        except Exception as exc:
            self._error = self._error or f'canonical_export: {type(exc).__name__}: {exc}'
            try:
                self.store.raise_incident(source=None, component='export', severity='bad', code='CANONICAL_EXPORT_FAILED', message=self._error, details={})
            except Exception:
                self._store_errors += 1
        self._compress_canonical()
        # Multi-source capture must not mean N full copies forever.  Workers first
        # finish independently (capture safety); only then deduplicate exact wire
        # payloads into a shared content-addressed evidence store.  Failure leaves all
        # originals untouched and is surfaced as a warning, never as silent loss.
        try:
            with self._lock:
                source_dirs = {name: tail.session_dir for name, tail in self.sources.items()}
            # Full-fidelity raw capture is intentionally temporary.  It maximizes the
            # chance of recovering a treasure amount while LIVE is still active, but
            # after finalization it mostly duplicates already-derived analytics and
            # targeted treasure evidence.  Default to aggressive post-session trim;
            # developers can opt in to permanent full raw retention for one run.
            keep_full_raw = str(os.environ.get("TLC_KEEP_FULL_RAW", "")).strip().lower() in {"1", "true", "yes", "on"}
            self._storage_compaction = compact_session_evidence(
                self.master, source_dirs, retain_full_raw=keep_full_raw
            )
            self.store.set_meta('storage_compaction', self._storage_compaction)
            self.store.recover_incident(source=None, component='storage', code='EVIDENCE_COMPACTION_FAILED')
        except Exception as exc:
            self._storage_compaction = {'error': f'{type(exc).__name__}: {exc}'}
            try:
                self.store.raise_incident(source=None, component='storage', severity='warn', code='EVIDENCE_COMPACTION_FAILED',
                                          message=self._storage_compaction['error'], details={})
            except Exception:
                self._store_errors += 1
        self._write_status(final=True)
        self._write_summary()
        try:
            self.store.close()
        except Exception:
            pass

    def _run(self):
        while not self._stop.is_set():
            try:
                self._drain_all(force=False)
                # PIPELINE_EXCEPTION is a *current* fault.  A successful receive cycle
                # proves the pipeline recovered, so clear the active error while the
                # incident remains in session history.  This preserves the operator's
                # requirement: recovered != forgotten, but recovered also != still bad.
                if self._pipeline_error:
                    try:
                        self.store.recover_incident(source=None, component='pipeline', code='PIPELINE_EXCEPTION')
                    except Exception:
                        self._store_errors += 1
                    self._pipeline_error = ''
                self._sync_transaction_health(successful_cycle=True)
                self._write_status()
            except Exception as exc:
                self._pipeline_error = f'{type(exc).__name__}: {exc}'
                self._error = self._pipeline_error
                try:
                    self.store.raise_incident(source=None, component='pipeline', severity='bad', code='PIPELINE_EXCEPTION', message=self._pipeline_error)
                except Exception:
                    self._store_errors += 1
                try:
                    self._sync_transaction_health(successful_cycle=False)
                except Exception:
                    pass
            self._stop.wait(0.20)

    def _sync_transaction_health(self, successful_cycle: bool) -> None:
        """Surface self-healed SQLite transaction anomalies as durable incidents.

        The v3.1.0 field failure proved that transaction recovery must be observable,
        not merely retried.  A recovered orphan becomes a historical warning; an actual
        transaction failure remains active until a later receive cycle succeeds.
        """
        diag = self.store.transaction_diagnostics()
        recoveries = int(diag.get('orphan_transaction_recoveries') or 0)
        failures = int(diag.get('transaction_failures') or 0)
        if recoveries > self._seen_tx_recoveries:
            delta = recoveries - self._seen_tx_recoveries
            self._seen_tx_recoveries = recoveries
            self.store.raise_incident(
                source=None, component='storage', severity='warn', code='SQLITE_ORPHAN_TRANSACTION_RECOVERED',
                message=f'SQLite recovered {delta} orphan transaction(s); source evidence remained durable',
                details=diag,
            )
            self.store.recover_incident(source=None, component='storage', code='SQLITE_ORPHAN_TRANSACTION_RECOVERED')
        if failures > self._seen_tx_failures:
            self._seen_tx_failures = failures
            self.store.raise_incident(
                source=None, component='storage', severity='bad', code='SQLITE_TRANSACTION_FAILURE',
                message=f'SQLite transaction failure count increased to {failures}', details=diag,
            )
        elif successful_cycle:
            self.store.recover_incident(source=None, component='storage', code='SQLITE_TRANSACTION_FAILURE')

    def _read_lines(self, tail: SourceTail):
        path = tail.clean_path
        archived = False
        try:
            f = path.open('rb')
        except FileNotFoundError:
            gz = Path(str(path) + '.gz')
            if tail.archive_complete or not gz.exists():
                return []
            f = gzip.open(gz, 'rb')
            archived = True
        out = []
        with f:
            try:
                if not archived and os.fstat(f.fileno()).st_size < tail.offset:
                    tail.offset = 0
            except Exception:
                pass
            f.seek(tail.offset)
            while True:
                line = f.readline()
                if not line:
                    if archived:
                        tail.archive_complete = True
                    break
                if not line.endswith(b'\n'):
                    break
                next_offset = f.tell()
                try:
                    rec = json.loads(line.decode('utf-8', 'replace'))
                    if isinstance(rec, dict):
                        out.append(rec)
                        tail.lines += 1
                        tail.last_line_at = time.time()
                    else:
                        tail.invalid += 1
                except Exception as exc:
                    tail.invalid += 1
                    try:
                        raw_text = line.decode('utf-8', 'replace').rstrip('\r\n')[:8192]
                        self.store.insert_quarantine(
                            source=tail.source, reason='invalid_clean_json', raw_text=raw_text,
                            raw_sha256=hashlib.sha256(line).hexdigest(),
                            details={'error': f'{type(exc).__name__}: {exc}', 'offset': int(tail.offset)},
                        )
                    except Exception:
                        self._store_errors += 1
                tail.offset = next_offset
        if not archived:
            try:
                tail.backlog_bytes = max(0, int(path.stat().st_size) - int(tail.offset))
            except Exception:
                tail.backlog_bytes = 0
        else:
            tail.backlog_bytes = 0
        return out

    def _drain_all(self, force: bool):
        now = time.time()
        with self._lock:
            tails = list(self.sources.values()) + list(self._retired_tails)
        # One receive cycle = one SQLite transaction. Raw/source CLEAN files remain
        # independently durable; the index can always be rebuilt by replay.
        with self.store.batch():
            for tail in tails:
                for rec in self._read_lines(tail):
                    source = str(rec.get('source') or tail.source)
                    rec['source'] = source
                    sid = source_event_id(source, rec)
                    key, strong = correlation_key(source, rec)
                    try:
                        inserted = self.store.insert_source_event(
                            source=source, source_event_id=sid, correlation_key=key, strong=strong, rec=rec,
                        )
                    except Exception:
                        self._store_errors += 1
                        continue
                    if not inserted:
                        continue
                    if strong and self._coverage_armed:
                        self._strong_keys.setdefault(source, set()).add(key)
                        self._strong_seen.setdefault(source, {}).setdefault(key, now)
                    result = self.merger.add(source, rec, now)
                    late = result.get('late_update') if isinstance(result, dict) else None
                    if late:
                        cid, canonical, refs = late
                        self._late_updates += 1
                        self._persist_canonical(cid, key, strong, canonical, refs, emit=False)
                        if cid in self._canonical_emitted and bool(result.get('projection_changed')):
                            self._projection_rebuild_needed = True
            for cid, canonical, refs in self.merger.ready(now, delay=1.25, force=force):
                merge = canonical.get('merge') if isinstance(canonical.get('merge'), dict) else {}
                key = str(merge.get('correlation_key') or '')
                strong = bool(merge.get('strong'))
                self._persist_canonical(cid, key, strong, canonical, refs, emit=True)
        # Cross-source amount observations can arrive a few seconds after cleanup.
        # Only after the grace window (or a forced final replay/stop) is an unknown
        # amount a real integrity incident.
        self._evaluate_pending_treasure_amounts(now, force=force)
        if self._projection_rebuild_needed:
            try:
                self._rebuild_projection_from_store()
                self._projection_rebuild_needed = False
                self.store.recover_incident(source=None, component='projection', code='CANONICAL_PROJECTION_REBUILD_FAILED')
            except Exception as exc:
                self._error = f'projection_rebuild: {type(exc).__name__}: {exc}'
                self._store_errors += 1
                try:
                    self.store.raise_incident(source=None, component='projection', severity='bad', code='CANONICAL_PROJECTION_REBUILD_FAILED', message=self._error, details={})
                except Exception:
                    pass
        if now - self._last_coverage_write >= 5.0:
            self._last_coverage_write = now
            cov = self.coverage()
            try:
                self.store.insert_coverage(
                    auth_strong=cov['auth_strong'], anon_strong=cov['anon_strong'], common_strong=cov['common_strong'],
                    match_ratio=cov['match_ratio'], auth_coverage=cov['auth_coverage'], anon_coverage=cov['anon_coverage'],
                    auth_only=cov['auth_only'], anon_only=cov['anon_only'],
                )
            except Exception:
                self._store_errors += 1
            self._evaluate_coverage(cov)
            self._evaluate_source_presence(now)
            self._evaluate_accounting(now)

    def _evaluate_pending_treasure_amounts(self, now: float, force: bool = False) -> None:
        for eid, pending in list(self._treasure_amount_pending.items()):
            state = pending.get('state') if isinstance(pending.get('state'), dict) else {}
            if bool(state.get('amount_known')):
                self.store.recover_incident(source=None, component='treasure', code=f'TREASURE_AMOUNT_MISSING:{eid}')
                self._treasure_amount_pending.pop(eid, None)
                continue
            if not force and float(pending.get('deadline') or 0.0) > now:
                continue
            lifecycles = {str(k) for k, v in (state.get('observed_lifecycles') or {}).items() if v}
            room = str(state.get('room_id') or pending.get('room_id') or '')
            self.store.raise_incident(
                source=None, component='treasure', severity='bad', code=f'TREASURE_AMOUNT_MISSING:{eid}',
                message=f'treasure {eid} reached terminal lifecycle without an observed amount',
                details={
                    'entity_id': eid, 'room_id': room, 'lifecycles': sorted(lifecycles),
                    'sources': state.get('sources') or [], 'amount_grace_sec': self._treasure_amount_grace_sec,
                },
            )
            self._treasure_amount_pending.pop(eid, None)

    def _persist_canonical(self, cid: str, key: str, strong: bool, canonical: dict, refs: list[tuple[str, str]], emit: bool):
        eligible = bool(canonical.get('projection_eligible', True))
        try:
            rev = self.store.upsert_canonical(
                canonical_id=cid, correlation_key=key, strong=strong,
                projection_eligible=eligible, rec=canonical, source_refs=refs,
            )
            canonical['canonical_revision'] = rev
            critical_conflicts = [x for x in (canonical.get('conflicts') or []) if isinstance(x, dict) and x.get('severity') == 'critical']
            if critical_conflicts:
                self.store.raise_incident(
                    source=None, component='correlation', severity='bad', code='CRITICAL_FIELD_CONFLICT',
                    message=f'critical cross-source field conflict in {normalized_kind(canonical)} event',
                    details={'canonical_id': cid, 'conflicts': critical_conflicts[:20]},
                )
            ent = self.merger.update_entity(canonical)
            if ent:
                (etype, eid, room), state = ent
                self.store.upsert_entity(etype, eid, room, state)
                # Operator-facing treasure success means "we know the amount".  A
                # cleanup/result shell without a positive amount is a real data-quality
                # failure even when every socket is still connected.  Keep it prominent
                # until another source (for example PirateTok DIRECT) supplies the amount.
                if etype == 'treasure_box':
                    if state.get('amount_conflict'):
                        self.store.raise_incident(source=None, component='treasure', severity='bad',
                            code=f'TREASURE_AMOUNT_CONFLICT:{eid}', message='Conflicting treasure amounts across lifecycle/source observations',
                            details=state.get('amount_observations') or {})
                    code = f'TREASURE_AMOUNT_MISSING:{eid}'
                    lifecycles = {str(k) for k, v in (state.get('observed_lifecycles') or {}).items() if v}
                    terminal = bool(lifecycles & {'result', 'cleanup', 'closed', 'finished'})
                    if bool(state.get('amount_known')):
                        self._treasure_amount_pending.pop(eid, None)
                        self.store.recover_incident(source=None, component='treasure', code=code)
                    elif terminal:
                        existing = self._treasure_amount_pending.get(eid) or {}
                        first_seen = float(existing.get('first_seen') or time.time())
                        self._treasure_amount_pending[eid] = {
                            'first_seen': first_seen,
                            'deadline': first_seen + self._treasure_amount_grace_sec,
                            'room_id': room, 'state': dict(state),
                        }
        except Exception:
            self._store_errors += 1
        self._canonical_count += 1 if emit else 0
        if emit and eligible and cid not in self._canonical_emitted:
            self._canonical_emitted.add(cid)
            self._projection_count += 1
            try:
                with self.canonical_path.open('a', encoding='utf-8', newline='\n') as f:
                    f.write(json.dumps(canonical, ensure_ascii=False, separators=(',', ':')) + '\n')
                    f.flush()
                if normalized_kind(canonical) == 'gift':
                    st = canonical.get('structured') if isinstance(canonical.get('structured'), dict) else {}
                    gift = st.get('gift') if isinstance(st.get('gift'), dict) else {}
                    try: qty = int(gift.get('quantity') or gift.get('repeat_count') or 1)
                    except Exception: qty = 1
                    try: unit = int(gift.get('diamond_count') or 0)
                    except Exception: unit = 0
                    self._projection_gift_count += 1
                    self._projection_gift_value += qty * unit
            except Exception as exc:
                self._error = f'canonical_write: {type(exc).__name__}: {exc}'
                self._store_errors += 1

    def coverage(self) -> dict:
        now = time.time()
        auth = self._strong_keys.get('authenticated', set())
        anon = self._strong_keys.get('anonymous', set())
        common = auth & anon
        largest = max(len(auth), len(anon))
        match_ratio = (len(common) / largest) if largest else None
        auth_coverage = (len(common) / len(auth)) if auth else None
        anon_coverage = (len(common) / len(anon)) if anon else None

        # Current-health coverage is sliding rather than lifetime cumulative. Without
        # this, a source that dies after a long healthy session can be hidden by tens
        # of thousands of old matches. Keys younger than the maturity delay are not
        # judged yet, so normal cross-route arrival jitter does not cause false alarms.
        cutoff = now - self._coverage_window_sec
        mature_before = now - self._coverage_maturity_sec
        auth_seen = self._strong_seen.get('authenticated', {})
        anon_seen = self._strong_seen.get('anonymous', {})
        for mapping in (auth_seen, anon_seen):
            stale = [k for k, ts in mapping.items() if ts < cutoff - self._coverage_maturity_sec]
            for k in stale:
                mapping.pop(k, None)
        union = set(auth_seen) | set(anon_seen)
        eligible = set()
        for key in union:
            times = [x for x in (auth_seen.get(key), anon_seen.get(key)) if x is not None]
            if times and min(times) >= cutoff and min(times) <= mature_before:
                eligible.add(key)
        wa = {k for k in eligible if k in auth_seen}
        wb = {k for k in eligible if k in anon_seen}
        wc = wa & wb
        wlargest = max(len(wa), len(wb))
        wratio = (len(wc) / wlargest) if wlargest else None
        return {
            'armed': bool(self._coverage_armed), 'started_at_unix': self._coverage_started_at,
            'auth_strong': len(auth), 'anon_strong': len(anon), 'common_strong': len(common),
            'match_ratio': match_ratio, 'auth_coverage': auth_coverage, 'anon_coverage': anon_coverage,
            'auth_only': len(auth - anon), 'anon_only': len(anon - auth),
            'window_sec': self._coverage_window_sec, 'maturity_sec': self._coverage_maturity_sec,
            'window_auth_strong': len(wa), 'window_anon_strong': len(wb), 'window_common_strong': len(wc),
            'window_match_ratio': wratio, 'window_auth_only': len(wa - wb), 'window_anon_only': len(wb - wa),
            'window_mature_total': len(eligible),
        }

    def report_source_state(self, source: str, snap: dict):
        snap = dict(snap or {})
        with self._lock:
            self._source_states[source] = snap
            healthy = {'running', 'receiving', 'connected'}
            source_state = str(snap.get('connection_state') or snap.get('state') or '').lower()
            if source == self.preferred_source and source_state in healthy and self._preferred_ready_at is None:
                self._preferred_ready_at = time.time()
            if not self._coverage_armed and len(self.expected_sources) > 1:
                if all(str((self._source_states.get(s) or {}).get('connection_state') or (self._source_states.get(s) or {}).get('state') or '').lower() in healthy for s in self.expected_sources):
                    # Exclude asymmetric startup history from cross-source coverage.
                    # From this point onward any gap is a real dual-source integrity gap.
                    for k in self._strong_keys:
                        self._strong_keys[k].clear()
                    for k in self._strong_seen:
                        self._strong_seen[k].clear()
                    self._coverage_armed = True
                    self._coverage_started_at = time.time()
        # Health can arrive before a newly spawned source has published its session
        # directory.  Keep the in-memory health snapshot immediately, but never insert
        # source_connections before the parent source row exists.  register_source()
        # flushes this pending state once registration is durable.
        with self._lock:
            source_registered = source in self.sources
            required_source = source in self.expected_sources
        if source_registered:
            try:
                self.store.update_connection(source, snap)
            except Exception as exc:
                # Supplemental/AUTO observers are deliberately non-blocking.  A failed
                # optional observer must never turn an otherwise healthy Collector red.
                # Required-route persistence failures still participate in core health.
                if required_source:
                    self._store_errors += 1
                    try:
                        self.store.raise_incident(
                            source=source, component='storage', severity='bad', code='SOURCE_CONNECTION_PERSIST_FAILED',
                            message=f'{type(exc).__name__}: {exc}', details={'source_state': snap},
                        )
                    except Exception:
                        pass
                else:
                    with self._lock:
                        current = dict(self._source_states.get(source) or {})
                        current['optional_persist_error'] = f'{type(exc).__name__}: {exc}'
                        self._source_states[source] = current
        if source_registered and required_source:
            try:
                self.store.recover_incident(source=source, component='storage', code='SOURCE_CONNECTION_PERSIST_FAILED')
            except Exception:
                pass
        state = str(snap.get('connection_state') or snap.get('state') or '').lower()
        error_class = str(snap.get('error_class') or '')
        disconnect_count = int(snap.get('disconnect_count') or 0)
        reason = str(snap.get('last_reason') or '').lower()
        normal_terminal = state in {'stopped','ended','offline'} and reason in {'manual_stop','live_ended','stream_ended','requested_stop','normal_stop'} and not error_class
        if not required_source:
            # Optional/AUTO sources are evidence enrichers.  Their state is persisted and
            # visible in the GUI, but disabled/unavailable/error/reconnect conditions do
            # not affect Availability/Integrity/Completeness and do not create incidents.
            # Clean up stale incidents produced by older builds if this DB is resumed.
            try:
                self.store.recover_incident(source=source, component='connection', code='SOURCE_NOT_HEALTHY')
                self.store.recover_incident(source=source, component='storage', code='SOURCE_CONNECTION_PERSIST_FAILED')
            except Exception:
                pass
            self._seen_disconnect_counts[source] = max(self._seen_disconnect_counts.get(source, 0), disconnect_count)
            return
        # Current-route incident. A normal LIVE end/manual stop is terminal but not a fault.
        if not normal_terminal and (state in {'error', 'reconnecting'} or error_class):
            severity = 'bad' if state == 'error' or error_class else 'warn'
            msg = f'{source}: {state or "unknown"}' + (f' / {error_class}' if error_class else '')
            self.store.raise_incident(source=source, component='connection', severity=severity, code='SOURCE_NOT_HEALTHY', message=msg, details=snap)
        elif state in {'running', 'receiving', 'connected'} or normal_terminal:
            self.store.recover_incident(source=source, component='connection', code='SOURCE_NOT_HEALTHY')
        # Historical abnormal disconnects are persisted even after recovery. Normal
        # stream completion/manual stop must not make an otherwise clean session yellow.
        prev = self._seen_disconnect_counts.get(source, 0)
        if disconnect_count > prev:
            self._seen_disconnect_counts[source] = disconnect_count
            if not normal_terminal:
                code = f'DISCONNECT_{disconnect_count}'
                self.store.raise_incident(source=source, component='connection', severity='warn', code=code, message=f'{source} disconnected during this session', details=snap)
        # A recovered route may report the same disconnect_count; recover the
        # historical incident without erasing it from the session journal.
        if disconnect_count > 0 and state in {'running', 'receiving', 'connected'}:
            self.store.recover_incident(source=source, component='connection', code=f'DISCONNECT_{disconnect_count}')

    def _evaluate_coverage(self, cov: dict):
        if 'authenticated' not in self.expected_sources or 'anonymous' not in self.expected_sources or not self._coverage_armed:
            return
        # Prefer the matured sliding window for current health. Fall back to session
        # cumulative only while the window has too little traffic to say anything.
        wa = int(cov.get('window_auth_strong') or 0)
        wb = int(cov.get('window_anon_strong') or 0)
        wtotal = int(cov.get('window_mature_total') or 0)
        ratio = cov.get('window_match_ratio') if wtotal >= 20 else cov.get('match_ratio')
        a = wa if wtotal >= 20 else int(cov.get('auth_strong') or 0)
        b = wb if wtotal >= 20 else int(cov.get('anon_strong') or 0)
        basis = 'window' if wtotal >= 20 else 'session'
        if a >= 50 and b >= 50 and ratio is not None and ratio < 0.85:
            self.store.raise_incident(
                source=None, component='correlation', severity='warn', code='CROSS_SOURCE_COVERAGE_LOW',
                message=f'cross-source strong-ID coverage is {ratio:.1%} ({basis})', details=cov,
            )
        else:
            self.store.recover_incident(source=None, component='correlation', code='CROSS_SOURCE_COVERAGE_LOW')
        hi, lo = max(a, b), min(a, b)
        skew_threshold = 20 if basis == 'window' else 50
        if hi >= skew_threshold and lo < hi * 0.50:
            self.store.raise_incident(
                source=None, component='correlation', severity='bad', code='SOURCE_COVERAGE_SKEW',
                message=f'source strong-ID counts are severely skewed ({basis}): authenticated={a}, anonymous={b}', details=cov,
            )
        else:
            self.store.recover_incident(source=None, component='correlation', code='SOURCE_COVERAGE_SKEW')

    def _evaluate_source_presence(self, now: float):
        # Allow normal startup stagger. In dual-source mode the anonymous worker is
        # intentionally launched only after the preferred route connects, so the grace
        # period starts from preferred-route readiness rather than process start.
        grace_origin = self._preferred_ready_at if len(self.expected_sources) > 1 else self._started_at
        if grace_origin is None or now - grace_origin < 15.0:
            return
        with self._lock:
            registered = set(self.sources)
            states = dict(self._source_states)
        for source in self.expected_sources:
            if source not in registered:
                self.store.raise_incident(
                    source=source, component='source', severity='bad', code='SOURCE_MISSING',
                    message=f'expected source {source} has not registered within startup grace', details={'registered': sorted(registered)},
                )
            else:
                self.store.recover_incident(source=source, component='source', code='SOURCE_MISSING')
            state = str((states.get(source) or {}).get('connection_state') or (states.get(source) or {}).get('state') or '').lower()
            if source in registered and source not in states:
                self.store.raise_incident(
                    source=source, component='health', severity='warn', code='SOURCE_HEALTH_UNKNOWN',
                    message=f'{source} source is registered but has no health heartbeat', details={},
                )
            elif state:
                self.store.recover_incident(source=source, component='health', code='SOURCE_HEALTH_UNKNOWN')
            hb = (states.get(source) or {}).get('last_heartbeat_at_unix')
            if hb not in (None, ''):
                try:
                    age = max(0.0, now - float(hb))
                except Exception:
                    age = 0.0
                if age > 15.0:
                    self.store.raise_incident(
                        source=source, component='health', severity='bad', code='SOURCE_HEARTBEAT_STALE',
                        message=f'{source} heartbeat is stale by {age:.1f}s', details={'heartbeat_age_sec': age, 'state': states.get(source) or {}},
                    )
                else:
                    self.store.recover_incident(source=source, component='health', code='SOURCE_HEARTBEAT_STALE')
        # A canonical tail should normally be almost caught up with its source CLEAN file.
        # This catches a healthy socket whose downstream canonical/index pipeline is lagging.
        total_backlog = 0
        with self._lock:
            tails_now = list(self.sources.values())
        for tail in tails_now:
            total_backlog += max(0, int(tail.backlog_bytes or 0))
            if tail.invalid > 0:
                self.store.raise_incident(
                    source=tail.source, component='pipeline', severity='warn', code='SOURCE_CLEAN_INVALID_RECORD',
                    message=f'{tail.source} CLEAN stream contains {tail.invalid} invalid record(s)', details={'invalid': tail.invalid},
                )
        if total_backlog > 5 * 1024 * 1024:
            self.store.raise_incident(
                source=None, component='pipeline', severity='bad', code='CANONICAL_PIPELINE_BACKLOG',
                message=f'canonical pipeline backlog is {total_backlog} bytes', details={'backlog_bytes': total_backlog},
            )
        elif total_backlog > 512 * 1024:
            self.store.raise_incident(
                source=None, component='pipeline', severity='warn', code='CANONICAL_PIPELINE_BACKLOG',
                message=f'canonical pipeline backlog is {total_backlog} bytes', details={'backlog_bytes': total_backlog},
            )
        else:
            self.store.recover_incident(source=None, component='pipeline', code='CANONICAL_PIPELINE_BACKLOG')

    def _evaluate_accounting(self, now: float):
        if now - self._last_accounting_check < 5.0:
            return
        self._last_accounting_check = now
        try:
            acc = self.store.gift_accounting()
            self._last_accounting = acc
            expected_count = int(acc.get('canonical_count') or 0)
            expected_value = int(acc.get('canonical_value') or 0)
            got_count = int(self._projection_gift_count)
            got_value = int(self._projection_gift_value)
            if expected_count != got_count or expected_value != got_value:
                self.store.raise_incident(
                    source=None, component='accounting', severity='bad', code='GIFT_PROJECTION_MISMATCH',
                    message=f'gift projection invariant failed: DB {expected_count}/{expected_value}, live {got_count}/{got_value}',
                    details={'database': acc, 'projection': {'count': got_count, 'value': got_value}},
                )
            else:
                self.store.recover_incident(source=None, component='accounting', code='GIFT_PROJECTION_MISMATCH')
        except Exception as exc:
            self._store_errors += 1
            self.store.raise_incident(
                source=None, component='accounting', severity='warn', code='ACCOUNTING_CHECK_FAILED',
                message=f'gift accounting check failed: {type(exc).__name__}: {exc}', details={},
            )


    def _rebuild_projection_from_store(self):
        records = self.store.projection_records()
        tmp = self.canonical_path.with_suffix('.jsonl.tmp')
        gift_count = 0
        gift_value = 0
        with tmp.open('w', encoding='utf-8', newline='\n') as f:
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False, separators=(',', ':')) + '\n')
                if normalized_kind(rec) == 'gift':
                    st = rec.get('structured') if isinstance(rec.get('structured'), dict) else {}
                    gift = st.get('gift') if isinstance(st.get('gift'), dict) else {}
                    try:
                        qty = int(gift.get('quantity') or gift.get('repeat_count') or 1)
                    except Exception:
                        qty = 1
                    try:
                        unit = int(gift.get('diamond_count') or 0)
                    except Exception:
                        unit = 0
                    gift_count += 1
                    gift_value += qty * unit
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        last_exc = None
        for attempt in range(6):
            try:
                os.replace(tmp, self.canonical_path)
                last_exc = None
                break
            except OSError as exc:
                last_exc = exc
                time.sleep(0.05 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
        self._projection_count = len(records)
        self._projection_gift_count = gift_count
        self._projection_gift_value = gift_value
        # Force the independent SQLite accounting invariant to re-evaluate on the
        # next cycle; a late preferred-source revision may have changed money truth.
        self._last_accounting_check = 0.0
        self._projection_generation += 1
        atomic_text_write(self.generation_path, str(self._projection_generation), encoding='ascii', retries=8)

    def snapshot(self) -> dict:
        cov = self.coverage()
        try:
            counts = self.store.counts()
            active = self.store.active_incidents()
            history = self.store.all_incidents(limit=20)
        except Exception:
            counts, active, history = {}, [], []
        with self._lock:
            source_states = {k: dict(v) for k, v in self._source_states.items()}
            tails = {
                k: {
                    'session_dir': str(v.session_dir), 'lines': v.lines, 'invalid': v.invalid, 'offset': v.offset,
                    'backlog_bytes': int(v.backlog_bytes or 0), 'last_line_at_unix': float(v.last_line_at or 0.0),
                }
                for k, v in self.sources.items()
            }
        expected_missing = [s for s in self.expected_sources if s not in source_states]
        current_ok = not active and not expected_missing and all(
            str(source_states.get(s, {}).get('connection_state') or source_states.get(s, {}).get('state') or '').lower() in {'running', 'receiving', 'connected'}
            for s in self.expected_sources
        )
        historical = len(history) > 0
        active_codes = {str(x.get('code') or '') for x in active}
        preferred_state = str(source_states.get(self.preferred_source, {}).get('connection_state') or source_states.get(self.preferred_source, {}).get('state') or '').lower()
        availability = 'ok' if preferred_state in {'running','receiving','connected'} else 'unavailable'
        bad_active = any(str(x.get('severity') or '').lower() == 'bad' for x in active)
        readiness = 'ready' if current_ok else ('degraded' if availability == 'ok' else 'not_ready')
        progress_bad = bool(active_codes & {'SOURCE_HEARTBEAT_STALE','SOURCE_COVERAGE_SKEW','CANONICAL_PIPELINE_BACKLOG'})
        progress = 'stalled' if progress_bad else 'progressing'
        completeness = 'complete' if current_ok and not (active_codes & {'CROSS_SOURCE_COVERAGE_LOW','SOURCE_COVERAGE_SKEW','SOURCE_MISSING'}) else 'incomplete'
        tx_diag = self.store.transaction_diagnostics()
        storage_error_active = any(
            str(x.get('severity') or '').lower() == 'bad' and str(x.get('component') or '').lower() in {'storage','pipeline','projection','accounting'}
            for x in active
        )
        treasure_states = [dict(v) for (etype, _eid, _room), v in self.merger.entities.items() if etype == 'treasure_box']
        treasure_health = {
            'entities': len(treasure_states),
            'amount_known': sum(1 for x in treasure_states if x.get('amount_known')),
            'amount_unknown': sum(1 for x in treasure_states if not x.get('amount_known')),
            'amount_conflict': sum(1 for x in treasure_states if x.get('amount_conflict')),
            'lifecycle_complete': sum(1 for x in treasure_states if x.get('lifecycle_complete')),
            'pending_terminal_amount_grace': len(self._treasure_amount_pending),
            'policy': 'unknown is not zero; positive amount survives later cleanup; positive-vs-positive disagreement is a conflict',
        }
        health_dimensions = {
            'liveness': 'alive' if not self._stop.is_set() else 'stopped',
            'readiness': readiness, 'availability': availability, 'progress': progress,
            'completeness': completeness, 'integrity': 'full' if current_ok and not historical else ('degraded' if current_ok else 'incomplete'),
            'bad_active': bad_active,
        }
        return {
            'version': '3.17.1', 'schema_version': '4.0', 'running': not self._stop.is_set(),
            'preferred_source': self.preferred_source, 'expected_sources': self.expected_sources,
            'sources': source_states, 'tails': tails, 'coverage': cov, 'db_counts': counts,
            'active_incidents': active, 'recent_incidents': history,
            'health_dimensions': health_dimensions,
            'current_full_health': bool(current_ok), 'session_had_incident': historical,
            'integrity': 'full' if current_ok and not historical else ('degraded' if current_ok else 'incomplete'),
            'pipeline_error': self._pipeline_error, 'last_error': self._error,
            'store_errors': self._store_errors, 'storage_error_active': storage_error_active,
            'db_transaction': tx_diag,
            'canonical_count': self._canonical_count, 'projection_count': self._projection_count,
            'late_updates': self._late_updates, 'gift_accounting': self._last_accounting,
            'treasure_health': treasure_health,
            'projection_gift_count': self._projection_gift_count, 'projection_gift_value': self._projection_gift_value,
            'pipeline_backlog_bytes': sum(int(x.get('backlog_bytes') or 0) for x in tails.values()),
            'projection_generation': self._projection_generation,
            'storage_compaction': self._storage_compaction,
            'uptime_sec': int(time.time() - self._started_at),
        }

    def _write_status(self, final: bool = False):
        obj = self.snapshot()
        obj['final'] = bool(final)
        atomic_json_write(self.status_path, obj, retries=8, raise_on_failure=False)

    def _write_summary(self):
        obj = self.snapshot()
        obj['db_quick_check'] = self.store.quick_check()
        atomic_json_write(self.summary_path, obj, retries=8, raise_on_failure=False)

    @staticmethod
    def _csv_safe(value):
        if value is None:
            return ''
        text = str(value)
        if text[:1] in ('=', '+', '-', '@'):
            return "'" + text
        return text

    @staticmethod
    def _flat_event(rec: dict) -> dict:
        st = rec.get('structured') if isinstance(rec.get('structured'), dict) else {}
        user = st.get('user') if isinstance(st.get('user'), dict) else {}
        gift = st.get('gift') if isinstance(st.get('gift'), dict) else {}
        env = st.get('envelope') if isinstance(st.get('envelope'), dict) else (st.get('treasure_box') if isinstance(st.get('treasure_box'), dict) else {})
        try: qty = int(gift.get('quantity') or gift.get('repeat_count') or (1 if gift else 0))
        except Exception: qty = 0
        try: unit = int(gift.get('diamond_count') or 0)
        except Exception: unit = 0
        return {
            'captured_at': rec.get('captured_at') or '', 'create_time': rec.get('create_time') or '',
            'kind': normalized_kind(rec), 'sources': '|'.join(rec.get('sources') or []),
            'room_id': rec.get('room_id') or '', 'msg_id': rec.get('msg_id') or '',
            'user_id': user.get('user_id') or '', 'unique_id': user.get('unique_id') or '', 'nickname': user.get('nickname') or '',
            'message': st.get('message') or st.get('original_message') or '',
            'gift_id': gift.get('gift_id') or gift.get('id') or '', 'gift_name': gift.get('name') or gift.get('name_en') or '',
            'gift_name_ja': gift.get('name_ja') or '', 'quantity': qty, 'diamond_count': unit, 'gift_value': qty * unit,
            'envelope_id': env.get('envelope_id') or '', 'lifecycle': env.get('lifecycle') or st.get('event_subtype') or '',
            'business_type': env.get('business_type') if env else '', 'treasure_pool_coins': env.get('treasure_pool_coins') if env else '',
            'total_spend_coins': env.get('total_spend_coins') if env else '', 'recipient_count': env.get('recipient_count') if env else '',
            'canonical_event_id': rec.get('canonical_event_id') or '', 'canonical_revision': rec.get('canonical_revision') or 1,
            'conflict_count': len(rec.get('conflicts') or []),
        }

    def _export_canonical_human(self):
        if not self.canonical_path.exists():
            return
        out_dir = self.master / 'canonical'
        out_dir.mkdir(parents=True, exist_ok=True)
        rows = []
        with self.canonical_path.open('r', encoding='utf-8') as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        rows.append(self._flat_event(rec))
                except Exception:
                    continue
        columns = ['captured_at','create_time','kind','sources','room_id','msg_id','user_id','unique_id','nickname','message',
                   'gift_id','gift_name','gift_name_ja','quantity','diamond_count','gift_value','envelope_id','lifecycle','business_type',
                   'treasure_pool_coins','total_spend_coins','recipient_count','canonical_event_id','canonical_revision','conflict_count']
        events_csv = out_dir / 'events.csv'
        with events_csv.open('w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=columns)
            w.writeheader()
            for row in rows:
                w.writerow({k: self._csv_safe(row.get(k)) for k in columns})
        counts = {}
        gift_qty = gift_value = 0
        treasure_ids = set()
        for row in rows:
            k = str(row.get('kind') or 'unknown')
            counts[k] = counts.get(k, 0) + 1
            if k == 'gift':
                gift_qty += int(row.get('quantity') or 0); gift_value += int(row.get('gift_value') or 0)
            if k == 'treasure_box' and row.get('envelope_id'):
                treasure_ids.add(str(row['envelope_id']))
        summary = {
            'collector_version': '3.17.1', 'schema_version': '4.0', 'canonical_events': len(rows),
            'gift_events': counts.get('gift',0), 'gift_quantity': gift_qty, 'gift_value': gift_value,
            'treasure_entities_observed': len(treasure_ids), 'comments': counts.get('comment',0), 'joins': counts.get('join',0),
            'likes': counts.get('like',0), 'shares': counts.get('share',0), 'follows': counts.get('follow',0),
        }
        with (out_dir/'summary.csv').open('w', encoding='utf-8-sig', newline='') as f:
            w=csv.writer(f);w.writerow(['key','value']);
            for k,v in summary.items(): w.writerow([k,v])
        # Keep Excel as a derived artifact; canonical JSON/SQLite remain source of truth.
        from openpyxl import Workbook
        wb=Workbook();ws=wb.active;ws.title='Events';ws.append(columns)
        for row in rows: ws.append([self._csv_safe(row.get(k)) for k in columns])
        sws=wb.create_sheet('Summary');sws.append(['key','value'])
        for k,v in summary.items(): sws.append([k,v])
        wb.save(self.master/'session_v3.xlsx')

    def _compress_canonical(self):
        if not self.canonical_path.exists():
            return
        gz = Path(str(self.canonical_path) + '.gz')
        try:
            # Deterministic gzip header (mtime=0) makes replay artifacts byte-identical
            # when canonical truth is identical.  This turns checksum comparison into a
            # useful release invariant rather than comparing only decompressed content.
            with self.canonical_path.open('rb') as src, gz.open('wb') as raw_dst:
                with gzip.GzipFile(filename='', mode='wb', fileobj=raw_dst, compresslevel=6, mtime=0) as dst:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk: break
                        dst.write(chunk)
            # Match the legacy session-finalization convention: the plain live file
            # disappears only after the gzip archive is fully closed. History can use
            # this as an unambiguous completed-session marker.
            self.canonical_path.unlink(missing_ok=True)
        except Exception:
            return
