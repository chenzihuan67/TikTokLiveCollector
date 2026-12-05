"""v3.17 lifecycle/concurrency regressions. No network required."""
from __future__ import annotations

import asyncio
import ast
import io
import gzip
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import atomic_io
import collector_direct
from collector_direct import DirectWorker

# gui.py is Windows-targeted because the production collector imports msvcrt. For
# Linux CI, provide only the two import-time collector attributes GUI needs; runtime
# lifecycle tests patch probe/start explicitly and never open a TikTok connection.
_core_stub = types.ModuleType("collector")
_core_stub.VERSION = "3.17.1"
_core_stub.DATA = Path(tempfile.gettempdir()) / "tlc-v317-test-data"
async def _stub_probe(_target):
    return {"live": False, "room_id": None, "reason": "stub"}
_core_stub.probe_live_room = _stub_probe
sys.modules["collector"] = _core_stub
from gui import CollectorController
from v3_merge import CanonicalMerger
from v3_store import SessionStore
from evidence_compactor import compact_session_evidence


class LifecycleV317(unittest.TestCase):

    def test_post_session_trim_discards_full_raw_but_keeps_treasure_and_clean(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "session"
            direct = root / "_direct"
            anon = root / "_anon"
            direct.mkdir(parents=True)
            anon.mkdir(parents=True)

            def write_gz(path, text):
                path.parent.mkdir(parents=True, exist_ok=True)
                with gzip.open(path, "wt", encoding="utf-8") as f:
                    f.write(text + "\n")

            # Large generic evidence should disappear after finalization.
            write_gz(root / "wire_messages.jsonl.gz", '{"method":"WebcastChatMessage"}')
            write_gz(anon / "websocket_messages_preparse.jsonl.gz", '{"kind":"websocket_message_preparse"}')
            write_gz(direct / "events_direct_raw.jsonl.gz", '{"event_name":"chat"}')
            write_gz(root / "events_raw.jsonl.gz", '{"kind":"unknown"}')

            # Analytical and treasure-targeted evidence must survive.
            (root / "events_clean.jsonl").write_text('{"kind":"gift"}\n', encoding="utf-8")
            write_gz(root / "treasure_wire_watch.jsonl.gz", '{"kind":"envelope_wire","envelope_id":"E1"}')
            (direct / "direct_treasure_forensics.jsonl").write_text(
                '{"kind":"envelope_without_amount","envelope_id":"E1"}\n', encoding="utf-8"
            )
            (root / "session.db").write_bytes(b"sqlite-placeholder")

            report = compact_session_evidence(
                root, {"authenticated": root, "anonymous": anon, "direct": direct},
                retain_full_raw=False,
            )
            self.assertEqual(report["algorithm"], "post-session-trim-v1")
            self.assertGreater(report["discarded_bytes"], 0)
            self.assertFalse((root / "wire_messages.jsonl.gz").exists())
            self.assertFalse((anon / "websocket_messages_preparse.jsonl.gz").exists())
            self.assertFalse((direct / "events_direct_raw.jsonl.gz").exists())
            self.assertFalse((root / "events_raw.jsonl.gz").exists())
            self.assertTrue((root / "events_clean.jsonl.gz").is_file())
            self.assertTrue((root / "treasure_wire_watch.jsonl.gz").is_file())
            self.assertTrue((direct / "direct_treasure_forensics.jsonl.gz").is_file())
            self.assertTrue((root / "session.db").is_file())
            self.assertTrue((root / "evidence" / "retention_manifest.json").is_file())

    def test_atomic_writer_survives_concurrent_writers(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "status.json"
            errors = []
            def writer(worker):
                try:
                    for i in range(30):
                        atomic_io.atomic_json_write(p, {"worker": worker, "i": i}, retries=8)
                except Exception as exc:
                    errors.append(exc)
            threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
            for t in threads: t.start()
            for t in threads: t.join()
            self.assertEqual(errors, [])
            obj = json.loads(p.read_text(encoding="utf-8"))
            self.assertIn(obj["worker"], range(8))
            self.assertIn(obj["i"], range(30))
            self.assertEqual(list(Path(td).glob("status.json.tmp.*")), [])

    def test_atomic_writer_retries_windows_sharing_violation(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "status.json"
            real = atomic_io.os.replace
            calls = {"n": 0}
            def flaky(src, dst):
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise PermissionError(13, "sharing violation")
                return real(src, dst)
            with patch("atomic_io.os.replace", side_effect=flaky):
                self.assertTrue(atomic_io.atomic_json_write(p, {"ok": True}, base_delay=0.001))
            self.assertGreaterEqual(calls["n"], 3)
            self.assertTrue(json.loads(p.read_text())["ok"])

    def test_manifest_failure_is_diagnostic_not_event_failure(self):
        with tempfile.TemporaryDirectory() as td:
            args = SimpleNamespace(target="@x", data_root=td, stop_file=str(Path(td)/"stop"), manifest_file=str(Path(td)/"manifest.json"), room_id="R")
            w = DirectWorker(args)
            with patch("collector_direct.atomic_json_write", return_value=False):
                w.write_manifest()
                w.write_manifest()
            self.assertEqual(w.manifest_error_count, 2)
            self.assertEqual(w.handler_error_count, 0)

    def test_treasure_entity_identity_ignores_missing_room_id(self):
        m = CanonicalMerger(preferred_source="anonymous")
        direct = {
            "kind": "treasure_box", "room_id": "", "source": "direct", "sources": ["direct"],
            "canonical_event_id": "c1", "captured_at": "2026-10-09T20:00:00+09:00",
            "structured": {"envelope": {"envelope_id": "8100000000000000000", "diamond_count": 20, "amount_source": "direct", "lifecycle": "create"}},
        }
        primary = {
            "kind": "treasure_box", "room_id": "8100000000000000001", "source": "anonymous", "sources": ["anonymous"],
            "canonical_event_id": "c2", "captured_at": "2026-10-09T20:01:00+09:00",
            "structured": {"envelope": {"envelope_id": "8100000000000000000", "diamond_count": None, "lifecycle": "cleanup"}},
        }
        m.update_entity(direct)
        key, state = m.update_entity(primary)
        self.assertEqual(key, ("treasure_box", "8100000000000000000", ""))
        self.assertEqual(len(m.entities), 1)
        self.assertEqual(state["room_id"], "8100000000000000001")
        self.assertEqual(state["room_ids"], ["8100000000000000001"])
        self.assertTrue(state["amount_known"])
        self.assertEqual(state["amount_coins"], 20)
        self.assertTrue(state["lifecycle_complete"])

    def test_store_has_one_treasure_row_across_room_variants(self):
        with tempfile.TemporaryDirectory() as td:
            store = SessionStore(Path(td) / "session.db")
            try:
                store.upsert_entity("treasure_box", "E1", "", {"entity_id": "E1", "room_id": "", "n": 1})
                store.upsert_entity("treasure_box", "E1", "R1", {"entity_id": "E1", "room_id": "R1", "n": 2})
                rows = store.list_entities("treasure_box")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["entity_id"], "E1")
                self.assertEqual(rows[0]["room_id"], "R1")
                db_rows = store.conn.execute("SELECT entity_id,room_id FROM entities WHERE entity_type='treasure_box'").fetchall()
                self.assertEqual([(r["entity_id"], r["room_id"]) for r in db_rows], [("E1", "")])
            finally:
                store.close()

    def test_1000_forensics_suppresses_generic_noise(self):
        with tempfile.TemporaryDirectory() as td:
            args = SimpleNamespace(target="@x", data_root=td, stop_file=str(Path(td)/"stop"), manifest_file=str(Path(td)/"manifest.json"), room_id="R")
            w = DirectWorker(args)
            w._raw = io.StringIO(); w._clean = io.StringIO(); w.write_manifest = lambda: None
            for _ in range(30):
                w.handle_event("social", SimpleNamespace(data={"common": {"priorityScore": 1000}, "duration": 1000}))
            self.assertEqual(w.target_1000_candidate_count, 30)
            self.assertEqual(w.target_1000_high_confidence_count, 0)
            self.assertEqual(w.target_1000_suppressed_count, 10)
            w.handle_event("envelope", SimpleNamespace(data={"display": 1, "envelopeInfo": {"envelopeId": "E1000", "diamondCount": 1000, "businessType": 1, "roomId": "R"}}))
            self.assertEqual(w.target_1000_high_confidence_count, 1)
            self.assertEqual(w.amount_count, 1)

    def test_probe_live_room_is_http_only_and_reports_room(self):
        class FakeWeb:
            signer = None
            async def fetch_room_id_from_html(self, uid): self.uid = uid; return 123456789
            async def fetch_room_id_from_api(self, uid): raise AssertionError("fallback should not run")
            async def fetch_is_live(self, room_id): return room_id == 123456789
            async def close(self): return None
        class FakeClient:
            def __init__(self, unique_id): self._unique_id = unique_id; self.web = FakeWeb()
            async def _resolve_user_id(self, value): return value.lstrip("@")
        tree = ast.parse(Path(__file__).with_name("collector.py").read_text(encoding="utf-8"))
        funcs = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in {"normalize_target", "probe_live_room"}]
        ns = {"TikTokLiveClient": FakeClient, "asyncio": asyncio}
        exec(compile(ast.Module(body=funcs, type_ignores=[]), "collector_probe_test", "exec"), ns)
        out = asyncio.run(ns["probe_live_room"]("@example_creator"))
        self.assertEqual(out, {"live": True, "room_id": "123456789", "reason": "live"})

    def test_waiter_ignores_old_room_then_starts_fresh_on_new_room(self):
        ctrl = CollectorController()
        ctrl.wait_poll_seconds = 0.05
        ctrl.target = "@example_creator"
        ctrl.last_session_rooms = {"OLD"}
        started = []
        ctrl.start = lambda target: started.append(target)
        answers = iter([
            {"live": True, "room_id": "OLD", "reason": "same room"},
            {"live": False, "room_id": None, "reason": "offline"},
            {"live": True, "room_id": "NEW", "reason": "live"},
        ])
        async def fake_probe(target): return next(answers)
        with patch("gui.core.probe_live_room", fake_probe):
            ctrl._enter_waiting_next("@example_creator", {"OLD"})
            ctrl.wait_thread.join(timeout=2)
        self.assertEqual(started, ["@example_creator"])
        self.assertEqual(ctrl.wait_last_room_id, "NEW")
        self.assertEqual(ctrl.status, "starting_next")

    def test_full_stop_cancels_waiter(self):
        ctrl = CollectorController()
        ctrl.wait_poll_seconds = 0.05
        async def fake_probe(target): return {"live": False, "room_id": None, "reason": "offline"}
        with patch("gui.core.probe_live_room", fake_probe):
            ctrl._enter_waiting_next("@example_creator", {"OLD"})
            time.sleep(0.08)
            ctrl.stop("full")
            t = ctrl.wait_thread
            if t: t.join(timeout=1)
        self.assertEqual(ctrl.status, "stopped")
        self.assertTrue(ctrl.wait_stop.is_set())

    def test_wait_next_can_be_selected_after_live_already_ended(self):
        ctrl = CollectorController()
        ctrl.wait_poll_seconds = 10
        ctrl.target = "@example_creator"
        ctrl.status = "stopped"
        ctrl.last_session_rooms = {"OLD"}
        with patch.object(ctrl, "_enter_waiting_next") as enter:
            ctrl.stop("wait_next")
        enter.assert_called_once_with("@example_creator", {"OLD"})

    def test_stopping_wait_state_not_overwritten_by_reconnect_snapshot(self):
        ctrl = CollectorController()
        ctrl.status = "stopping_wait_next"
        ctrl.collector = SimpleNamespace(connection_snapshot=lambda: {"state": "running"})
        state = ctrl.snapshot()
        self.assertEqual(state["status"], "stopping_wait_next")

    def test_no_pre_room_direct_launch_call_remains(self):
        text = (Path(__file__).with_name("gui.py")).read_text(encoding="utf-8")
        self.assertNotIn("_primary_connected(None)", text)
        self.assertIn("if room_id in (None, \"\", 0):", text)


    def test_live_ended_never_restarts_shadow_worker(self):
        ctrl = CollectorController()
        ctrl.shadow_proc = SimpleNamespace(pid=1234, poll=lambda: 1)
        collector = SimpleNamespace(stop_requested=False, end_reason="live_ended")
        with patch.object(ctrl, "_start_shadow") as start_shadow:
            ctrl._recover_worker("anonymous", {"state": "reconnecting", "last_reason": "UserOfflineError"}, collector)
        start_shadow.assert_not_called()
        self.assertFalse(hasattr(ctrl, "_worker_recovery_clocks"))

    def test_signal_all_worker_stops_writes_every_stop_file(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ctrl = CollectorController()
            ctrl.shadow_stop_file = base / "shadow.stop"
            ctrl.direct_stop_file = base / "direct.stop"
            ctrl.aux_sources = {
                "node": {"stop_file": base / "node.stop"},
                "tikfinity": {"stop_file": base / "tikfinity.stop"},
            }
            ctrl._signal_all_worker_stops()
            for name in ("shadow.stop", "direct.stop", "node.stop", "tikfinity.stop"):
                self.assertEqual((base / name).read_text(encoding="ascii"), "stop\n")

    def test_process_stats_preserves_waiting_lifecycle_state(self):
        ctrl = CollectorController()
        ctrl.status = "waiting_next"
        ctrl.collector = SimpleNamespace(
            connection_snapshot=lambda: {"state": "reconnecting"},
            storage_errors={},
        )
        state = ctrl.process_stats()
        self.assertEqual(state["status"], "waiting_next")


if __name__ == "__main__":
    unittest.main(verbosity=2)
