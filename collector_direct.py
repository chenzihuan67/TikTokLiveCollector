from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import re
import sys
import time
import traceback
from atomic_io import atomic_json_write
from collections import Counter, deque
from datetime import datetime
from pathlib import Path

from piratetok_adapter import normalize_envelope_event

VERSION = "3.17.1"


def _cookie_value(header: str, name: str) -> str:
    for item in str(header or "").split(";"):
        key, sep, value = item.strip().partition("=")
        if sep and key.strip().lower() == name.lower():
            return value.strip()
    return ""


def _patch_piratetok_ttwid(cookie_header: str) -> bool:
    """Use the browser/session ttwid before PirateTok performs a blocked bootstrap GET."""
    ttwid = _cookie_value(cookie_header, "ttwid")
    if not ttwid:
        return False
    import importlib
    patched = 0
    modules = []
    for name in ("piratetok_live.auth.ttwid", "piratetok_live.auth", "piratetok_live.client"):
        try:
            modules.append(importlib.import_module(name))
        except Exception:
            continue
    for mod in modules:
        for name in list(vars(mod)):
            if "ttwid" not in name.lower():
                continue
            old = getattr(mod, name, None)
            if callable(old):
                if inspect.iscoroutinefunction(old):
                    async def replacement_async(*args, **kwargs):
                        return ttwid
                    setattr(mod, name, replacement_async)
                else:
                    def replacement_sync(*args, **kwargs):
                        return ttwid
                    setattr(mod, name, replacement_sync)
                patched += 1
    return bool(patched)


def _target_hits(value, target=1000, path="$", depth=0, hits=None, max_hits=48):
    """Find exact numeric/text target occurrences in decoded PirateTok events.

    Diagnostic only: paths found here never become treasure amount without mapped Envelope evidence.
    """
    if hits is None:
        hits = []
    if len(hits) >= max_hits or depth > 14:
        return hits
    if isinstance(value, bool) or value is None:
        return hits
    if isinstance(value, (int, float)):
        try:
            if float(value).is_integer() and int(value) == int(target):
                hits.append({"path": path, "kind": "number", "value": int(target)})
        except Exception:
            pass
        return hits
    if isinstance(value, str):
        if re.search(rf"(?<![0-9A-Za-z]){int(target)}(?![0-9A-Za-z])", value):
            hits.append({"path": path, "kind": "text", "value": int(target), "text": value[:300]})
        return hits
    if isinstance(value, dict):
        for k, v in value.items():
            _target_hits(v, target, f"{path}.{k}", depth + 1, hits, max_hits)
            if len(hits) >= max_hits:
                break
        return hits
    if isinstance(value, (list, tuple, set)):
        for i, v in enumerate(value):
            _target_hits(v, target, f"{path}[{i}]", depth + 1, hits, max_hits)
            if len(hits) >= max_hits:
                break
    return hits


def _treasure_named(event_name: str, data) -> bool:
    tokens = ("envelope", "treasure", "portal", "lucky", "redpacket", "red_envelope", "box")
    name = str(event_name or "").lower()
    if any(t in name for t in tokens):
        return True
    try:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":")).lower()[:12000]
    except Exception:
        text = str(data).lower()[:12000]
    return any(t in text for t in tokens)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def safe_jsonable(value, depth=0):
    if depth > 12:
        return repr(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return {"__bytes_hex__": value.hex()}
    if isinstance(value, dict):
        return {str(k): safe_jsonable(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [safe_jsonable(v, depth + 1) for v in value]
    if hasattr(value, "to_dict"):
        try:
            return safe_jsonable(value.to_dict(), depth + 1)
        except Exception:
            pass
    if hasattr(value, "__dict__"):
        try:
            return safe_jsonable(vars(value), depth + 1)
        except Exception:
            pass
    return repr(value)


class DirectWorker:
    def __init__(self, args):
        self.args = args
        self.target = args.target if args.target.startswith("@") else "@" + args.target
        self.username = self.target.lstrip("@")
        self.root = Path(args.data_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.clean_path = self.root / "events_clean.jsonl"
        self.raw_path = self.root / "events_direct_raw.jsonl"
        self.manifest = Path(args.manifest_file)
        self.stop_file = Path(args.stop_file)
        self.event_counts = Counter()
        self.envelope_count = 0
        self.amount_count = 0
        self.last_event_at = ""
        self.last_heartbeat_at = time.time()
        self.state = "starting"
        self.connection_state = "starting"
        self.last_reason = ""
        self.error_class = ""
        self.package_version = ""
        self.room_id = str(args.room_id or "")
        self.registered_events = []
        self.handler_error_count = 0
        self.last_handler_error = ""
        self.last_traceback = ""
        self.reconnect_count = 0
        self.reconnect_attempt = 0
        self.last_disconnect_at = ""
        self.last_connected_at = ""
        self.client = None
        self.started_at = now_iso()
        self._clean = None
        self._raw = None
        self.forensics_path = self.root / "direct_treasure_forensics.jsonl"
        self.target_1000_candidate_count = 0
        self.target_1000_high_confidence_count = 0
        self.target_1000_context_count = 0
        self.target_1000_suppressed_count = 0
        self.target_1000_low_sample_count = 0
        self.target_1000_low_sample_limit = 20
        self.manifest_error_count = 0
        self.last_manifest_error = ""
        self.recent_target_1000_candidates = deque(maxlen=16)
        self.recent_treasure_events = deque(maxlen=24)

    def write_manifest(self):
        obj = {
            "version": VERSION,
            "role": "direct_source",
            "library": "piratetok-live-py",
            "library_version": self.package_version,
            "pid": os.getpid(),
            "state": self.state,
            "connection_state": self.connection_state,
            "session_dir": str(self.root),
            "target": self.target,
            "room_id": self.room_id,
            "last_event_at": self.last_event_at,
            "last_heartbeat_at_unix": self.last_heartbeat_at,
            "last_reason": self.last_reason,
            "error_class": self.error_class,
            "event_count": int(sum(self.event_counts.values())),
            "event_counts": dict(self.event_counts),
            "envelope_count": int(self.envelope_count),
            "amount_count": int(self.amount_count),
            "registered_events": list(self.registered_events),
            "handler_error_count": int(self.handler_error_count),
            "last_handler_error": self.last_handler_error,
            "last_traceback": self.last_traceback,
            "reconnect_count": int(self.reconnect_count),
            "reconnect_attempt": int(self.reconnect_attempt),
            "last_disconnect_at": self.last_disconnect_at,
            "last_connected_at": self.last_connected_at,
            "target_1000_candidate_count": int(self.target_1000_candidate_count),
            "target_1000_high_confidence_count": int(self.target_1000_high_confidence_count),
            "target_1000_context_count": int(self.target_1000_context_count),
            "target_1000_suppressed_count": int(self.target_1000_suppressed_count),
            "target_1000_low_sample_count": int(self.target_1000_low_sample_count),
            "manifest_error_count": int(self.manifest_error_count),
            "last_manifest_error": self.last_manifest_error,
            "recent_target_1000_candidates": list(self.recent_target_1000_candidates),
            "recent_treasure_events": list(self.recent_treasure_events),
            "forensics_file": str(self.forensics_path),
            "started_at": self.started_at,
        }
        try:
            ok = atomic_json_write(self.manifest, obj, retries=8, raise_on_failure=False)
            if not ok:
                self.manifest_error_count += 1
                self.last_manifest_error = "atomic manifest replace failed after retries"
        except Exception as exc:
            # Status/diagnostic output must never break TikTok event capture.
            self.manifest_error_count += 1
            self.last_manifest_error = f"{type(exc).__name__}: {exc}"[:1000]

    def _write_forensics(self, row):
        try:
            with self.forensics_path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        except Exception:
            self.handler_error_count += 1
            self.last_handler_error = traceback.format_exc(limit=6)

    def handle_event(self, event_name: str, evt):
        ts = now_iso()
        if self.connection_state != "connected":
            self.last_connected_at = ts
            self.reconnect_attempt = 0
            self.error_class = ""
            if self.reconnect_count:
                self.last_reason = "reconnected with existing session/browser ttwid"
        self.last_event_at = ts
        self.last_heartbeat_at = time.time()
        self.state = "running"
        self.connection_state = "connected"
        self.event_counts[event_name] += 1
        data = safe_jsonable(getattr(evt, "data", evt))
        raw = {
            "captured_at": ts,
            "source": "direct",
            "transport": "piratetok-live-py",
            "event_name": event_name,
            "data": data,
        }
        self._raw.write(json.dumps(raw, ensure_ascii=False, separators=(",", ":")) + "\n")
        self._raw.flush()

        hits_1000 = _target_hits(data, 1000)
        named_treasure = _treasure_named(event_name, data)
        if hits_1000:
            # Generic 1000 values (duration/priority scores/etc.) are extremely noisy.
            # Keep them in low-priority forensic context, while separately counting only
            # Envelope/treasure-named or money-shaped paths as high-confidence candidates.
            money_tokens = ("diamond", "coin", "spend", "amount", "treasure", "envelope", "pool", "promotion")
            money_hits = [h for h in hits_1000 if any(tok in str(h.get("path") or "").lower() for tok in money_tokens)]
            # A 1000-diamond normal gift is not treasure evidence. Require treasure/
            # Envelope context *and* a money-shaped field for high confidence.
            high_hits = money_hits if named_treasure else []
            confidence = "high" if high_hits else ("context" if named_treasure else "low")
            candidate = {
                "captured_at": ts, "event_name": event_name,
                "target": 1000, "hits": (high_hits or hits_1000[:8])[:24],
                "treasure_named": bool(named_treasure),
                "confidence": confidence,
            }
            self.target_1000_candidate_count += 1
            if confidence == "high":
                self.target_1000_high_confidence_count += 1
            elif confidence == "context":
                self.target_1000_context_count += 1
            # Do not write thousands of priorityScore/duration=1000 rows. Preserve a
            # small low-confidence sample, plus every context/high-confidence hit.
            keep = confidence != "low" or self.target_1000_low_sample_count < self.target_1000_low_sample_limit
            if keep:
                if confidence == "low":
                    self.target_1000_low_sample_count += 1
                self.recent_target_1000_candidates.append(candidate)
                self._write_forensics({"kind": "target_1000_candidate", **candidate,
                                       "note": "Diagnostic-only candidate; high confidence requires treasure context plus a money-shaped field path."})
            else:
                self.target_1000_suppressed_count += 1
        if named_treasure:
            compact = {"captured_at": ts, "event_name": event_name,
                       "has_1000_candidate": bool(hits_1000), "hit_count": len(hits_1000)}
            self.recent_treasure_events.append(compact)
            self._write_forensics({"kind": "treasure_named_event", **compact})

        rec = normalize_envelope_event(event_name, data, self.target, room_id_hint=self.room_id, captured_at=ts)
        if rec is not None:
            rec["collector_session_id"] = self.root.name
            env = ((rec.get("structured") or {}).get("envelope") or {})
            rid = str(env.get("room_id") or rec.get("room_id") or "")
            if rid:
                self.room_id = rid
                rec["room_id"] = rid
            self.envelope_count += 1
            try:
                amount = int(env.get("diamond_count")) if env.get("diamond_count") is not None else None
            except Exception:
                amount = None
            if amount is not None and amount > 0:
                self.amount_count += 1
            else:
                self._write_forensics({
                    "kind": "envelope_without_amount", "captured_at": ts, "event_name": event_name,
                    "envelope_id": env.get("envelope_id"), "display": env.get("display"),
                    "business_type": env.get("business_type"),
                    "recent_target_1000_candidates": list(self.recent_target_1000_candidates)[-8:],
                    "recent_treasure_events": list(self.recent_treasure_events)[-8:],
                    "note": "Temporal candidates are context only; amount remains unknown unless a mapped positive Envelope field is observed.",
                })
            self._clean.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            self._clean.flush()
        self.write_manifest()

    def _discover_event_types(self, EventType):
        items = []
        seen = set()
        # Enum-like classes.
        try:
            for item in EventType:
                name = str(getattr(item, "name", "") or getattr(item, "value", "") or item)
                key = repr(item)
                if key not in seen:
                    seen.add(key); items.append((name, item))
        except Exception:
            pass
        # Attribute-bag implementations (the README uses EventType.chat).
        for name in dir(EventType):
            if name.startswith("_"):
                continue
            try:
                item = getattr(EventType, name)
            except Exception:
                continue
            if callable(item):
                continue
            key = repr(item)
            if key in seen:
                continue
            seen.add(key); items.append((name, item))
        return items

    async def _stop_client(self):
        c = self.client
        if c is None:
            return
        for name in ("disconnect", "close", "stop"):
            fn = getattr(c, name, None)
            if not callable(fn):
                continue
            try:
                result = fn()
                if inspect.isawaitable(result):
                    await result
                return
            except Exception:
                continue

    async def heartbeat_loop(self):
        while not self.stop_file.exists():
            self.last_heartbeat_at = time.time()
            self.write_manifest()
            await asyncio.sleep(1.0)

    async def run(self):
        direct_site = os.environ.get("TLC_PIRATETOK_SITE", "").strip()
        if direct_site:
            sys.path.insert(0, direct_site)
        try:
            from piratetok_live import TikTokLiveClient, EventType
            try:
                from importlib.metadata import version as dist_version
                self.package_version = dist_version("piratetok-live-py")
            except Exception:
                self.package_version = "unknown"
        except Exception as exc:
            self.state = self.connection_state = "error"
            self.error_class = type(exc).__name__
            self.last_reason = f"PirateTok import failed: {exc}"
            self.write_manifest()
            raise

        cookie_header = os.environ.get("TLC_PIRATETOK_COOKIES", "").strip()
        used_session_ttwid = _patch_piratetok_ttwid(cookie_header)

        self._clean = self.clean_path.open("a", encoding="utf-8", newline="\n", buffering=1)
        self._raw = self.raw_path.open("a", encoding="utf-8", newline="\n", buffering=1)
        hb = asyncio.create_task(self.heartbeat_loop())
        attempt = 0
        try:
          while not self.stop_file.exists():
            self.client = TikTokLiveClient(self.username)
            self.registered_events = []
            if cookie_header:
                fn = getattr(self.client, "cookies", None)
                if callable(fn):
                    self.client = fn(cookie_header) or self.client
            if used_session_ttwid:
                self.last_reason = "session/browser ttwid supplied; bootstrap request bypassed"
            # Keep upstream's own connection model intact. Only tune resilience knobs
            # explicitly documented by PirateTok; no cookies/signing server are used.
            for method, value in (("timeout", 15), ("max_retries", 10), ("stale_timeout", 90)):
                fn = getattr(self.client, method, None)
                if callable(fn):
                    try:
                        self.client = fn(value) or self.client
                    except Exception:
                        pass

            registered = 0
            for name, event_type in self._discover_event_types(EventType):
                # Register the entire public event surface. We only promote Envelope
                # observations into canonical CLEAN; every decoded event is retained in
                # direct RAW so a renamed treasure event can still be diagnosed.
                def make_handler(event_name):
                    def _handler(evt):
                        try:
                            self.handle_event(event_name, evt)
                        except Exception:
                            self.handler_error_count += 1
                            self.last_handler_error = traceback.format_exc(limit=8)
                            self.last_reason = self.last_handler_error
                            self.error_class = "DirectEventHandlerError"
                            self.write_manifest()
                    return _handler
                try:
                    self.client.on(event_type)(make_handler(name))
                    self.registered_events.append(name)
                    registered += 1
                except Exception:
                    continue
            if not registered:
                raise RuntimeError("PirateTok EventType surface could not be registered")

            self.state = "running"
            self.connection_state = "reconnecting" if attempt else "connecting"
            self.reconnect_attempt = attempt
            self.write_manifest()
            conn = asyncio.create_task(self.client.connect())
            while True:
                if self.stop_file.exists():
                    self.state = "stopping"
                    self.connection_state = "stopping"
                    self.write_manifest()
                    await self._stop_client()
                    conn.cancel()
                    break
                if conn.done():
                    exc = conn.exception() if not conn.cancelled() else None
                    self.last_disconnect_at = now_iso()
                    self.reconnect_count += 1
                    self.state = "running"
                    self.connection_state = "reconnecting"
                    self.error_class = type(exc).__name__ if exc else ""
                    terminal_offline = False
                    if exc:
                        try:
                            self.last_traceback = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-16000:]
                        except Exception:
                            self.last_traceback = repr(exc)
                        self.last_reason = (str(exc) or type(exc).__name__)[:2000]
                        txt = (type(exc).__name__ + " " + str(exc)).lower()
                        terminal_offline = bool(sum(self.event_counts.values()) > 0 and ("useroffline" in txt or "is offline" in txt))
                    else:
                        self.last_traceback = ""
                        self.last_reason = "direct connector returned; reconnect scheduled"
                    if terminal_offline:
                        self.state = "ended"
                        self.connection_state = "stopped"
                        self.last_reason = "live_ended"
                    self.write_manifest()
                    if terminal_offline:
                        return
                    break
                await asyncio.sleep(0.25)
            await asyncio.gather(conn, return_exceptions=True)
            if self.stop_file.exists():
                break
            # A decoded event proves that the preceding connection succeeded, so a
            # later disconnect starts a fresh backoff cycle instead of inheriting an
            # arbitrarily large delay from older failures.
            if self.reconnect_attempt == 0:
                attempt = 0
            attempt += 1
            self.reconnect_attempt = attempt
            delay = min(30.0, 1.0 * (2 ** min(attempt - 1, 5)))
            deadline = time.monotonic() + delay
            while not self.stop_file.exists() and time.monotonic() < deadline:
                await asyncio.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
          self.state = "stopped"
          self.connection_state = "stopped"
          self.error_class = ""
          self.last_reason = "stop requested"
        finally:
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)
            try:
                if self._clean: self._clean.close()
            except Exception: pass
            try:
                if self._raw: self._raw.close()
            except Exception: pass
            self.last_heartbeat_at = time.time()
            self.write_manifest()


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--target", required=True)
    p.add_argument("--data-root", required=True)
    p.add_argument("--stop-file", required=True)
    p.add_argument("--manifest-file", required=True)
    p.add_argument("--room-id", default="")
    return p.parse_args()


def main():
    args = parse_args()
    w = DirectWorker(args)
    try:
        asyncio.run(w.run())
        return 0
    except Exception as exc:
        w.state = w.connection_state = "error"
        w.error_class = type(exc).__name__
        w.last_reason = str(exc)
        try: w.write_manifest()
        except Exception: pass
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
