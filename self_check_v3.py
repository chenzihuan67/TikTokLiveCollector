from __future__ import annotations

"""Offline v3 release self-check.

This deliberately avoids TikTok network access. It validates the local canonical
pipeline invariants that must remain true regardless of upstream transport:
strong-ID dual-source dedupe, money accounting, treasure entity aggregation,
incident persistence, SQLite integrity, deterministic replay and exports.
"""

from contextlib import closing
from datetime import timedelta
import gzip
import json
import sqlite3
import tempfile
import time
from pathlib import Path

from v3_pipeline import V3Pipeline
from v3_merge import CanonicalMerger
from piratetok_adapter import normalize_envelope_event
from evidence_compactor import compact_session_evidence


def _event(source: str, msg_id: str, *, kind: str = "comment", structured: dict | None = None, captured: str = "2026-09-19T15:00:00+09:00") -> dict:
    if structured is None:
        structured = {"type": kind, "message": "hello", "user": {"user_id": "U1", "nickname": "测试🦋"}}
    return {
        "schema_version": "4.0",
        "collector_version": "3.19.0",
        "source": source,
        "room_id": "SELFTEST_ROOM",
        "msg_id": msg_id,
        "kind": kind,
        "captured_at": captured,
        "create_time": "1789788000000",
        "raw_event_class": "SelfTestEvent",
        "structured": structured,
    }


def _write(path: Path, rows: list[dict]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    with (path / "events_clean.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def _write_gzip_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def run() -> dict:
    from audience_analytics import JST, _pending_job, _tables

    with closing(sqlite3.connect(':memory:')) as db:
        _tables(db)
        _assert(_pending_job(db) is None, 'empty audience database has a pending job')
    _assert(JST.utcoffset(None) == timedelta(hours=9), 'audience JST offset mismatch')
    # Health telemetry must be driven by the collector supervisor itself, not by
    # browser polling. Keep this release invariant cheap enough to verify on every
    # one-click startup without importing the network stack.
    gui_text = Path(__file__).with_name("gui.py").read_text(encoding="utf-8")
    _assert("def _start_v3_health_monitor" in gui_text, "supervisor health monitor missing")
    _assert("self._start_v3_health_monitor(c, pipeline, auth_enabled)" in gui_text, "supervisor health monitor not launched")
    _assert("['gift_img','image'],['gift_en','English'],['gift_ja','日本語'],['qty','quantity'],['unit','unit'],['total','totalValue']" in gui_text, "gift detail columns missing")
    _assert("def _start_aux_node" in gui_text, "ALL_CHANNELS Node launcher missing")
    _assert("def _start_aux_browser_dom" in gui_text, "ALL_CHANNELS Browser DOM launcher missing")
    policy_text = Path(__file__).with_name("source_policy.py").read_text(encoding="utf-8")
    _assert('"browser_dom":{"enabled":False,"required":False}' in policy_text, "Browser DOM must be disabled by default")
    _assert('"piratetok_js", "piratetok_js"' in gui_text, "PirateTok JS launch missing")
    _assert('"node_connector_auth", "node_connector_auth"' in gui_text, "authenticated Node connector launch missing")
    direct_text = Path(__file__).with_name("collector_direct.py").read_text(encoding="utf-8")
    _assert("direct connector returned; reconnect scheduled" in direct_text, "direct reconnect loop missing")
    from treasure_forensics import decode_webcast_envelope, synthetic_envelope_payload, classify_method
    _assert(not classify_method("WebcastGiftPanelUpdateMessage")["treasure_related"], "GiftPanelUpdate must not be treasure")
    _env = decode_webcast_envelope(synthetic_envelope_payload(envelope_id="SELFTEST-1000", business_type=1, diamond_count=1000, people_count=7, display=1))
    _assert(_env["total_spend_coins"] == 1000 and _env["recipient_count"] == 7, "Envelope amount/people semantics")
    _portal = decode_webcast_envelope(synthetic_envelope_payload(envelope_id="SELFTEST-PORTAL-1000", business_type=4, diamond_count=600, people_count=400, display=1))
    _assert(_portal["total_spend_coins"] == 600, "Portal protocol amount remains conservative")
    _assert(_portal["legacy_portal_total_coins"] == 1000, "v2.21-v3.10 Portal compatibility total restored")

    # Multi-source storage regression: exact wire payloads from two live source folders
    # are stored once, source observations remain reconstructable, and replay inputs
    # outside the output session tree are never mutated by compaction.
    with tempfile.TemporaryDirectory(prefix="tlc_v33_compact_") as ctd:
        croot = Path(ctd)
        live = croot / "live"
        anon_live = live / "_anon"
        payload = "dGVzdC1wYXlsb2Fk"
        import base64, hashlib
        pb = base64.b64decode(payload)
        sha = hashlib.sha256(pb).hexdigest()
        row = {"t":"2026-09-19T20:00:00+09:00","method":"WebcastChatMessage","msg_id":"1","payload_size_bytes":len(pb),"payload_sha256":sha,"payload_b64":payload}
        pre = {"t":"2026-09-19T20:00:00+09:00","kind":"websocket_message_preparse","payload_size_bytes":len(pb),"payload_sha256":sha,"payload_b64":payload}
        _write_gzip_jsonl(live / "wire_messages.jsonl.gz", [dict(row, source="authenticated")])
        _write_gzip_jsonl(anon_live / "wire_messages.jsonl.gz", [dict(row, source="anonymous")])
        _write_gzip_jsonl(live / "websocket_messages_preparse.jsonl.gz", [pre])
        _write_gzip_jsonl(anon_live / "websocket_messages_preparse.jsonl.gz", [pre])
        report = compact_session_evidence(live, {"authenticated":live,"anonymous":anon_live})
        _assert(report["wire"]["observations"] == 2, "wire observations preserved")
        _assert(report["wire"]["unique_payloads"] == 1, "wire payload exact dedupe")
        _assert((live / "evidence" / "wire_payloads.jsonl.gz").is_file(), "shared wire payload archive")
        _assert(not (live / "wire_messages.jsonl.gz").exists(), "auth wire source compacted")
        _assert(not (anon_live / "wire_messages.jsonl.gz").exists(), "anon wire source compacted")
        external = croot / "historical"
        external.mkdir()
        ext_wire = external / "wire_messages.jsonl.gz"
        _write_gzip_jsonl(ext_wire, [dict(row, source="authenticated")])
        replay_out = croot / "replay_out"
        replay_out.mkdir()
        compact_session_evidence(replay_out, {"authenticated": external})
        _assert(ext_wire.is_file(), "external replay evidence remains read-only")

    # v3.4 supplemental-source health invariant: AUTO/optional integrations are
    # visible evidence enrichers, not required routes. Missing TikFinity, a failed Node
    # connector, or an unconfigured AUTH route must not make the session unhealthy.
    with tempfile.TemporaryDirectory(prefix="tlc_v34_optional_") as otd:
        oroot = Path(otd)
        omaster = oroot / "master"
        anon_dir = oroot / "anon"
        opt_dir = oroot / "optional"
        _write(anon_dir, [])
        _write(opt_dir, [])
        op = V3Pipeline(omaster, preferred_source="anonymous", expected_sources=["anonymous"])
        op.register_source("anonymous", anon_dir, role="required-selfcheck", required=True)
        op.register_source("tikfinity", opt_dir, role="optional-selfcheck", required=False)
        op.report_source_state("anonymous", {"connection_state":"connected","state":"connected","disconnect_count":0})
        op.report_source_state("tikfinity", {"connection_state":"error","state":"error","disconnect_count":7,"error_class":"NotInstalled","last_reason":"optional source unavailable"})
        opt_codes = {str(x.get("code") or "") for x in op.store.active_incidents()}
        _assert("SOURCE_NOT_HEALTHY" not in opt_codes, "optional source error does not create health incident")
        _assert(not any(str(x.get("source") or "") == "tikfinity" for x in op.store.active_incidents()), "optional source excluded from active health")
        _assert(op.expected_sources == ["anonymous"], "unconfigured AUTH excluded from expected source set")
        op.stop()

    # v3.4 amount resolver invariant: an explicit positive treasure amount from any
    # independent implementation must beat a preferred route's proto3/default zero.
    # Positive-vs-positive disagreement is retained as a critical conflict.
    def _treasure_rec(amount, source_name):
        env = {
            "envelope_id":"ENV-MULTI","lifecycle":"cleanup","business_type":4,
            "diamond_count":amount,"treasure_pool_coins":amount,
            "field_presence":{"diamond_count": bool(amount)},
            "amount_source": source_name if amount else "",
        }
        return {"room_id":"SELFTEST_ROOM","msg_id":"TREASURE-MSG","kind":"treasure_box","structured":{"type":"treasure_box","envelope":dict(env),"treasure_box":dict(env)}}
    mm = CanonicalMerger("authenticated")
    mm.add("authenticated", _treasure_rec(0, "authenticated"), time.time())
    mm.add("direct", _treasure_rec(600, "direct"), time.time())
    merged600 = mm.ready(time.time()+2, force=True)[0][1]
    _assert(merged600["structured"]["envelope"]["diamond_count"] == 600, "supplemental positive treasure amount enriches preferred cleanup zero")
    _assert(merged600["structured"]["envelope"]["amount_source"] == "direct", "active direct treasure amount source provenance")
    _assert(not any(c.get("severity") == "critical" for c in merged600.get("conflicts") or []), "implicit zero does not create false critical amount conflict")
    # Entity amount is monotonic evidence: once a positive value is known, a later
    # amount-less cleanup for the same EnvelopeID must not erase it.
    em = CanonicalMerger("authenticated")
    positive_canonical = _treasure_rec(600, "direct")
    positive_canonical["canonical_event_id"] = "c-positive"
    positive_canonical["sources"] = ["direct"]
    _, es1 = em.update_entity(positive_canonical)
    cleanup_canonical = _treasure_rec(None, "authenticated")
    cleanup_canonical["structured"]["envelope"]["lifecycle"] = "cleanup"
    cleanup_canonical["structured"]["treasure_box"]["lifecycle"] = "cleanup"
    cleanup_canonical["canonical_event_id"] = "c-cleanup"
    cleanup_canonical["sources"] = ["authenticated"]
    _, es2 = em.update_entity(cleanup_canonical)
    _assert(es1.get("amount_coins") == 600 and es2.get("amount_coins") == 600, "later cleanup cannot erase known treasure amount")

    legacy_merger = CanonicalMerger(preferred_source="authenticated")
    legacy_struct = {"type":"treasure_box","envelope":{"envelope_id":"PORTAL-LEGACY","business_type":4,"diamond_count":600,"treasure_pool_coins":600,"people_count":400,"recipient_count":400},"treasure_box":{"envelope_id":"PORTAL-LEGACY","business_type":4,"diamond_count":600,"treasure_pool_coins":600,"people_count":400,"recipient_count":400}}
    legacy_rec = {"room_id":"SELFTEST_ROOM","msg_id":"PORTAL-LEGACY-MSG","kind":"treasure_box","structured":legacy_struct}
    legacy_merger.add("authenticated", legacy_rec, time.time())
    legacy_merged = legacy_merger.ready(time.time(), force=True)[0][1]
    legacy_env = legacy_merged["structured"]["envelope"]
    _assert(legacy_env.get("diamond_count") == 600, "legacy Portal keeps protocol amount 600")
    _assert(legacy_env.get("legacy_portal_total_coins") == 1000, "legacy Portal canonical compatibility total 1000")
    _, legacy_entity = legacy_merger.update_entity(legacy_merged)
    _assert(legacy_entity.get("legacy_portal_total_coins") == 1000, "legacy Portal entity total persists")
    mc = CanonicalMerger("authenticated")
    mc.add("direct", _treasure_rec(600, "direct"), time.time())
    mc.add("tikfinity", _treasure_rec(1000, "tikfinity"), time.time())
    merged_conflict = mc.ready(time.time()+2, force=True)[0][1]
    _assert(any(c.get("kind") == "treasure_amount_conflict" and c.get("severity") == "critical" for c in merged_conflict.get("conflicts") or []), "positive treasure amount disagreement stays critical")

    # Cross-source treasure observations are naturally skewed by a few seconds.  A
    # cleanup shell must enter a short pending state, not immediately poison the whole
    # session history.  If an optional route supplies 600 within the grace window, no
    # TREASURE_AMOUNT_MISSING incident should ever be created.
    with tempfile.TemporaryDirectory(prefix="tlc_v34_treasure_grace_") as gtd:
        groot = Path(gtd)
        ga, gx, gout = groot / "auth", groot / "aux", groot / "master"
        shell = {
            "type":"treasure_box","event_subtype":"envelope",
            "envelope":{"envelope_id":"ENV-GRACE","lifecycle":"cleanup","business_type":4,"diamond_count":None},
            "treasure_box":{"envelope_id":"ENV-GRACE","lifecycle":"cleanup","business_type":4,"diamond_count":None},
        }
        amount = {
            "type":"treasure_box","event_subtype":"envelope",
            "envelope":{"envelope_id":"ENV-GRACE","lifecycle":"observed","business_type":4,"diamond_count":600,"treasure_pool_coins":600,"amount_source":"direct","field_presence":{"diamond_count":True}},
            "treasure_box":{"envelope_id":"ENV-GRACE","lifecycle":"observed","business_type":4,"diamond_count":600,"treasure_pool_coins":600,"amount_source":"direct","field_presence":{"diamond_count":True}},
        }
        _write(ga, [_event("authenticated", "grace-shell", kind="treasure_box", structured=shell)])
        _write(gx, [])
        gp = V3Pipeline(gout, preferred_source="authenticated", expected_sources=["authenticated"])
        gp.register_source("authenticated", ga, role="required", required=True)
        gp.register_source("direct", gx, role="optional", required=False)
        gp.report_source_state("authenticated", {"connection_state":"connected","state":"connected","disconnect_count":0})
        gp.report_source_state("direct", {"connection_state":"connected","state":"connected","disconnect_count":0})
        gp._drain_all(force=False)
        for pending in gp.merger.pending.values():
            pending.first_seen -= 2.0
        gp._drain_all(force=False)
        _assert(not any(str(x.get("code") or "").startswith("TREASURE_AMOUNT_MISSING") for x in gp.store.all_incidents()), "treasure grace avoids premature incident")
        with (gx / "events_clean.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(_event("direct", "", kind="treasure_box", structured=amount), ensure_ascii=False, separators=(",", ":")) + "\n")
        gp._drain_all(force=False)
        for pending in gp.merger.pending.values():
            pending.first_seen -= 2.0
        gp._drain_all(force=False)
        _assert(not any(str(x.get("code") or "").startswith("TREASURE_AMOUNT_MISSING") for x in gp.store.all_incidents()), "amount arriving inside grace keeps clean session history")
        entity = gp.store.conn.execute("SELECT state_json FROM entities WHERE entity_type='treasure_box' AND entity_id='ENV-GRACE'").fetchone()
        estate = json.loads(entity["state_json"])
        _assert(estate.get("amount_coins") == 600, "grace-window supplemental amount persisted")
        gp.stop()

    # v3.1.0 field regression: explicit application BEGIN must never collide with an
    # implicit sqlite3 transaction.  The store therefore runs in SQLite autocommit
    # outside batch(), and an unexpected orphan transaction is rolled back, counted
    # and recovered before the next receive-cycle transaction begins.
    with tempfile.TemporaryDirectory(prefix="tlc_v3_txcheck_") as txd:
        tx_store = V3Pipeline(Path(txd) / "master", preferred_source="anonymous", expected_sources=["anonymous"])
        _assert(tx_store.store.conn.isolation_level is None, "SQLite explicit/autocommit transaction mode")
        tx_store.store.conn.execute("BEGIN")
        _assert(tx_store.store.conn.in_transaction, "synthetic orphan transaction setup")
        with tx_store.store.batch():
            tx_store.store.set_meta("tx_regression", {"ok": True})
        diag = tx_store.store.transaction_diagnostics()
        _assert(not diag["in_transaction"], "transaction closed after batch")
        _assert(diag["batch_depth"] == 0, "batch depth restored")
        _assert(diag["orphan_transaction_recoveries"] >= 1, "orphan transaction recovery counted")
        # A normal second batch must also succeed; this is the exact operation that
        # failed repeatedly in the first v3.1.0 live field run.
        with tx_store.store.batch():
            tx_store.store.set_meta("tx_regression_2", 2)
        _assert(not tx_store.store.conn.in_transaction, "second explicit batch clean")
        tx_store.stop(wait=False)

    with tempfile.TemporaryDirectory(prefix="tlc_v3_selfcheck_") as td:
        root = Path(td)
        auth = root / "auth"
        anon = root / "anon"
        out = root / "master"

        gift = {"type": "gift", "gift": {"gift_id": "G100", "quantity": 2, "diamond_count": 50}, "user": {"user_id": "UG"}}
        treasure_create = {
            "type": "treasure_box",
            "event_subtype": "envelope",
            "treasure_box": {"envelope_id": "ENV1", "lifecycle": "create", "business_type": 1, "diamond_count": 1000},
            "envelope": {"envelope_id": "ENV1", "lifecycle": "create", "business_type": 1, "diamond_count": 1000},
        }
        treasure_cleanup = {
            "type": "treasure_box",
            "event_subtype": "envelope",
            "treasure_box": {"envelope_id": "ENV1", "lifecycle": "cleanup", "business_type": 1},
            "envelope": {"envelope_id": "ENV1", "lifecycle": "cleanup", "business_type": 1},
        }

        auth_rows = [
            _event("authenticated", "c1"),
            _event("authenticated", "g1", kind="gift", structured=gift),
            _event("authenticated", "t-create", kind="treasure_box", structured=treasure_create),
            _event("authenticated", "t-clean", kind="treasure_box", structured=treasure_cleanup),
        ]
        anon_rows = [
            _event("anonymous", "c1"),
            _event("anonymous", "g1", kind="gift", structured=gift),
            _event("anonymous", "t-clean", kind="treasure_box", structured=treasure_cleanup),
        ]
        _write(auth, auth_rows)
        _write(anon, anon_rows)

        p = V3Pipeline(out, preferred_source="authenticated", expected_sources=["authenticated", "anonymous"])
        p.register_source("authenticated", auth, role="selfcheck", required=True)
        # Exact v3.1.0 live-start race regression: anonymous health may become visible
        # before its manifest/session_dir has been registered.  This must be buffered
        # in memory rather than violating source_connections -> sources FK ordering.
        p.report_source_state("anonymous", {"connection_state": "starting", "state": "starting", "disconnect_count": 0})
        _assert(p.store.counts()["source_events"] == 0, "pre-registration health does not corrupt storage")
        p.register_source("anonymous", anon, role="selfcheck", required=True)
        p.report_source_state("authenticated", {"connection_state": "connected", "state": "connected", "disconnect_count": 0})
        p.report_source_state("anonymous", {"connection_state": "connected", "state": "connected", "disconnect_count": 0})
        _assert(p._store_errors == 0, "source-health registration race has zero storage errors")
        p._drain_all(force=True)
        p._evaluate_accounting(10**12)

        snap = p.snapshot()
        _assert(snap["coverage"]["auth_strong"] == 4, "AUTH strong count")
        _assert(snap["coverage"]["anon_strong"] == 3, "ANON strong count")
        _assert(snap["coverage"]["common_strong"] == 3, "common strong count")
        _assert(abs(float(snap["coverage"]["match_ratio"]) - 0.75) < 1e-9, "coverage ratio")
        # Rolling health coverage must detect current gaps rather than being hidden by
        # long-session cumulative history. Mature these synthetic keys explicitly.
        mature = time.time() - 10.0
        for mapping in p._strong_seen.values():
            for key in list(mapping):
                mapping[key] = mature
        rolling = p.coverage()
        _assert(abs(float(rolling["window_match_ratio"]) - 0.75) < 1e-9, "rolling coverage ratio")
        _assert(snap["gift_accounting"]["canonical_count"] == 1, "canonical gift count")
        _assert(snap["gift_accounting"]["canonical_value"] == 100, "canonical gift value")
        _assert(snap["projection_gift_count"] == 1 and snap["projection_gift_value"] == 100, "projection gift invariant")

        # A transient problem must remain in the session history after recovery.
        p.report_source_state("anonymous", {"connection_state": "reconnecting", "state": "reconnecting", "disconnect_count": 1, "error_class": "SelfCheckTimeout"})
        p.report_source_state("anonymous", {"connection_state": "connected", "state": "connected", "disconnect_count": 1})
        _assert(p.snapshot()["session_had_incident"] is True, "recovered incident persistence")
        _assert(p.snapshot()["integrity"] == "degraded", "recovered incident keeps session integrity degraded")

        # Malformed CLEAN evidence is quarantined rather than silently discarded.
        with (auth / "events_clean.jsonl").open("ab") as fh:
            fh.write(b"{not-json}\n")
        p._drain_all(force=True)
        _assert(p.store.counts()["quarantine_records"] == 1, "invalid CLEAN quarantine")

        # Re-running the same source files must be idempotent.
        before = p.store.counts()
        p._drain_all(force=True)
        after = p.store.counts()
        _assert(before["source_events"] == after["source_events"], "source event idempotence")
        _assert(before["canonical_events"] == after["canonical_events"], "canonical idempotence")

        p.stop()

        con = sqlite3.connect(out / "session.db")
        try:
            quick = con.execute("PRAGMA quick_check").fetchone()[0]
            _assert(quick == "ok", f"SQLite quick_check={quick}")
            entities = con.execute("SELECT entity_type,entity_id,state_json FROM entities").fetchall()
            _assert(any(e[0] == "treasure_box" and e[1] == "ENV1" for e in entities), "treasure entity")
        finally:
            con.close()

        _assert((out / "events_canonical.jsonl.gz").is_file(), "canonical gzip export")
        gz_header = (out / "events_canonical.jsonl.gz").read_bytes()[:10]
        _assert(len(gz_header) >= 8 and gz_header[4:8] == b"\x00\x00\x00\x00", "deterministic gzip mtime")
        with gzip.open(out / "events_canonical.jsonl.gz", "rt", encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        # 4 AUTH observations + 3 ANON collapse to four distinct canonical events.
        _assert(len(rows) == 4, f"canonical row count={len(rows)}")
        _assert((out / "canonical" / "events.csv").is_file(), "canonical CSV")
        _assert((out / "session_v3.xlsx").is_file(), "canonical Excel")

        # A preferred-source observation arriving after initial projection must revise
        # canonical truth and atomically rebuild the live projection.
        late_auth, late_anon, late_out = root / "late_auth", root / "late_anon", root / "late_master"
        anon_gift = _event("anonymous", "late-gift", kind="gift", structured={"type":"gift","gift":{"gift_id":"G2","quantity":1,"diamond_count":120},"user":{"user_id":"UL"}})
        auth_gift = _event("authenticated", "late-gift", kind="gift", structured={"type":"gift","gift":{"gift_id":"G2","quantity":1,"diamond_count":100},"user":{"user_id":"UL"}})
        _write(late_auth, [])
        _write(late_anon, [anon_gift])
        q = V3Pipeline(late_out, preferred_source="authenticated", expected_sources=["authenticated","anonymous"])
        q.register_source("authenticated", late_auth, role="selfcheck", required=True)
        q.register_source("anonymous", late_anon, role="selfcheck", required=True)
        q.report_source_state("authenticated", {"connection_state":"connected","state":"connected","disconnect_count":0})
        q.report_source_state("anonymous", {"connection_state":"connected","state":"connected","disconnect_count":0})
        q._drain_all(force=True)
        with (late_auth / "events_clean.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(auth_gift, ensure_ascii=False, separators=(",", ":")) + "\n")
        q._drain_all(force=False)
        q._evaluate_accounting(time.time() + 10.0)
        late_snap = q.snapshot()
        _assert(late_snap["projection_generation"] >= 1, "late revision projection generation")
        _assert(late_snap["projection_gift_value"] == 100, "late preferred projection value")
        _assert(late_snap["gift_accounting"]["canonical_value"] == 100, "late preferred DB value")
        _assert(q.store.counts()["canonical_revisions"] == 1, "canonical superseded-revision history")
        q.stop()

        # Whole-wheel DIRECT adapter regression: a PirateTok Envelope observation with
        # diamondCount=600 must enrich the same treasure entity whose TikTokLive sources
        # only saw a cleanup shell.  Missing amount stays None, never synthetic zero.
        direct_sample = {
            "display": 1,
            "envelopeInfo": {
                "envelopeId": "ENV600", "businessType": 4, "diamondCount": 600,
                "peopleCount": 400, "unpackAt": 1789790400, "roomId": "SELFTEST_ROOM",
                "sendUserId": "UDIRECT", "sendUserName": "Direct Tester",
            },
        }
        direct_rec = normalize_envelope_event("envelope", direct_sample, "@selftest", room_id_hint="SELFTEST_ROOM", captured_at="2026-09-19T20:00:00+09:00")
        _assert(direct_rec is not None, "PirateTok envelope adapter produced record")
        direct_env = direct_rec["structured"]["envelope"]
        _assert(direct_env["diamond_count"] == 600, "PirateTok treasure amount=600")
        _assert(direct_env["legacy_portal_total_coins"] == 1000, "PirateTok legacy Portal 600+400 compatibility total")
        _assert(direct_env["amount_source"] == "piratetok-live-py", "PirateTok amount provenance")
        missing_rec = normalize_envelope_event("envelope", {"display": 2, "envelopeInfo": {"envelopeId": "ENVEMPTY", "businessType": 4, "roomId": "SELFTEST_ROOM"}}, "@selftest", room_id_hint="SELFTEST_ROOM")
        _assert(missing_rec["structured"]["envelope"]["diamond_count"] is None, "absent direct amount remains unknown")

        t_auth, t_anon, t_direct, t_out = root / "treasure_auth", root / "treasure_anon", root / "treasure_direct", root / "treasure_master"
        cleanup600 = {
            "type": "treasure_box", "event_subtype": "envelope",
            "treasure_box": {"envelope_id": "ENV600", "lifecycle": "cleanup", "business_type": 4, "diamond_count": None, "source_gap": True},
            "envelope": {"envelope_id": "ENV600", "lifecycle": "cleanup", "business_type": 4, "diamond_count": None, "source_gap": True},
        }
        unknown_cleanup = {
            "type": "treasure_box", "event_subtype": "envelope",
            "treasure_box": {"envelope_id": "ENVUNKNOWN", "lifecycle": "cleanup", "business_type": 4, "diamond_count": None, "source_gap": True},
            "envelope": {"envelope_id": "ENVUNKNOWN", "lifecycle": "cleanup", "business_type": 4, "diamond_count": None, "source_gap": True},
        }
        _write(t_auth, [_event("authenticated", "cleanup-600", kind="treasure_box", structured=cleanup600), _event("authenticated", "cleanup-unknown", kind="treasure_box", structured=unknown_cleanup)])
        _write(t_anon, [_event("anonymous", "cleanup-600", kind="treasure_box", structured=cleanup600), _event("anonymous", "cleanup-unknown", kind="treasure_box", structured=unknown_cleanup)])
        _write(t_direct, [direct_rec])
        r = V3Pipeline(t_out, preferred_source="authenticated", expected_sources=["authenticated", "anonymous", "direct"])
        r.register_source("authenticated", t_auth, role="selfcheck", required=True)
        r.register_source("anonymous", t_anon, role="selfcheck", required=True)
        r.register_source("direct", t_direct, role="piratetok-live-py-0.2.0/direct-wss", required=True)
        for src in ("authenticated", "anonymous", "direct"):
            r.report_source_state(src, {"connection_state": "connected", "state": "connected", "disconnect_count": 0, "last_heartbeat_at_unix": time.time()})
        r._drain_all(force=True)
        entities = {x["entity_id"]: json.loads(x["state_json"]) for x in r.store.conn.execute("SELECT entity_id,state_json FROM entities WHERE entity_type='treasure_box'").fetchall()}
        _assert(entities["ENV600"]["amount_known"] is True and entities["ENV600"]["amount_coins"] == 600, "DIRECT amount enriches cleanup-only entity")
        _assert(entities["ENV600"]["legacy_portal_total_known"] is True and entities["ENV600"]["legacy_portal_total_coins"] == 1000, "DIRECT legacy Portal total enriches same entity in parallel")
        active_codes = {str(x.get("code") or "") for x in r.store.active_incidents()}
        _assert("TREASURE_AMOUNT_MISSING:ENV600" not in active_codes, "known treasure amount has no missing-amount incident")
        _assert("TREASURE_AMOUNT_MISSING:ENVUNKNOWN" in active_codes, "cleanup-only unknown amount is prominent incident")
        r.stop()

        return {
            "ok": True,
            "sqlite": "ok",
            "source_events": 7,
            "canonical_events": 4,
            "common_strong": 3,
            "coverage": 0.75,
            "gift_count": 1,
            "gift_value": 100,
            "treasure_entity": "ENV1",
            "recovered_incident_persisted": True,
            "rolling_coverage": 0.75,
            "quarantine_records": 1,
            "late_revision_projection": True,
            "canonical_revision_history": True,
            "multisource_storage_compaction": True,
            "gui_independent_health_monitor": True,
            "sqlite_explicit_transaction_mode": True,
            "sqlite_orphan_transaction_recovery": True,
            "source_health_registration_race": True,
            "deterministic_gzip": True,
            "piratetok_direct_amount": 600,
            "piratetok_absent_amount_is_unknown": True,
            "treasure_amount_incident": True,
            "optional_source_failure_not_health_fault": True,
            "auth_unconfigured_not_expected": True,
            "multi_source_positive_amount_resolution": 600,
            "multi_source_amount_conflict_detected": True,
            "treasure_amount_grace_no_false_incident": True,
            "unicode_sample": "测试🦋",
        }


def main() -> int:
    try:
        result = run()
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=True, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
