from __future__ import annotations

"""Offline treasure evidence replay for v3.17.1.

Usage:
  python treasure_replay.py <session-directory> [--out treasure_diagnosis.json]

Works with either live ``wire_messages.jsonl(.gz)`` or post-session content-addressed
``evidence/wire_observations.jsonl.gz`` + ``wire_payloads.jsonl.gz``.
"""

import argparse
import base64
import gzip
import json
from collections import Counter
from pathlib import Path
from typing import Iterable

from treasure_forensics import classify_method, decode_wire_row, summarize_rows, target_integer_hits


def _jsonl(path: Path) -> Iterable[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict):
                yield obj


def iter_wire(session: Path):
    """Yield every reusable raw protobuf observation available for this session.

    Primary TikTokLive evidence is preferred in content-addressed form after stop.
    v3.16 additionally consumes every Node Connector rawData corpus file so one
    real stream can be replayed against later decoders without another live test.
    """
    primary_done = False
    for name in ("wire_messages.jsonl.gz", "wire_messages.jsonl"):
        p = session / name
        if p.is_file():
            yield from _jsonl(p)
            primary_done = True
            break
    if not primary_done:
        obs = session / "evidence" / "wire_observations.jsonl.gz"
        payloads = session / "evidence" / "wire_payloads.jsonl.gz"
        if obs.is_file() and payloads.is_file():
            by_sha = {}
            for row in _jsonl(payloads):
                sha = str(row.get("payload_sha256") or "")
                if sha:
                    by_sha[sha] = row.get("payload_b64") or ""
            for row in _jsonl(obs):
                out = dict(row)
                out["payload_b64"] = by_sha.get(str(row.get("payload_sha256") or ""), "")
                yield out

    # Parallel Node workers write every protobuf message, not just known Envelope
    # events.  Preserve them as additional source-tagged replay observations.
    for p in sorted(session.glob("_aux_*_data/events_node_wire.jsonl*")):
        for row in _jsonl(p):
            out = dict(row)
            out["method"] = str(out.get("method") or out.get("message_type") or "")
            out.setdefault("msg_id", "")
            out.setdefault("t", out.get("captured_at"))
            out.setdefault("payload_sha256", "")
            yield out


def analyze(session: Path) -> dict:
    decoded = []
    method_counts = Counter()
    sources = Counter()
    target_1000_candidates = []
    for row in iter_wire(session):
        method = str(row.get("method") or "")
        method_counts[method or "(empty)"] += 1
        sources[str(row.get("source") or "unknown")] += 1
        cls = classify_method(method)
        try:
            raw_payload = base64.b64decode(row.get("payload_b64") or "")
        except Exception:
            raw_payload = b""
        if raw_payload and len(target_1000_candidates) < 240:
            probe = target_integer_hits(raw_payload, targets=(1000,), max_depth=5, max_nodes=800)
            if probe.get("hit_count"):
                target_1000_candidates.append({
                    "t": row.get("t"), "source": row.get("source"), "method": method,
                    "msg_id": row.get("msg_id"), "payload_sha256": row.get("payload_sha256"),
                    "hits": probe.get("hits"),
                })
        if method == "WebcastEnvelopeMessage" or cls["treasure_related"] or method == "WebcastGiftPanelUpdateMessage":
            decoded.append(decode_wire_row(row))
    summary = summarize_rows(decoded)
    cleanup_ids = [str(e.get("envelope_id")) for e in summary["envelopes"] if e.get("lifecycle") == "cleanup" and not e.get("amount_observed") and e.get("envelope_id")]
    verdict = "no_envelope_observed"
    if summary["positive_amount_envelope_count"]:
        verdict = "positive_amount_observed"
    elif summary["cleanup_without_amount_count"]:
        verdict = "cleanup_only_upstream_gap"
    return {
        "format": "tlc-treasure-replay-v1",
        "session": session.name,
        "verdict": verdict,
        "sources": dict(sources),
        "all_method_counts": dict(method_counts.most_common()),
        "treasure": summary,
        "cleanup_only_envelope_ids": cleanup_ids,
        "target_1000_candidates_all_methods": target_1000_candidates,
        "confirmed_1000_envelopes": [e for e in summary["envelopes"] if e.get("diamond_count") == 1000],
        "legacy_portal_1000_envelopes": [e for e in summary["envelopes"] if e.get("legacy_portal_total_coins") == 1000],
        "interpretation": {
            "parallel_semantics": "Protocol amount is field #5. For business_type=4, the historical v2.21-v3.10 field5+field6 result is retained separately as legacy_portal_total_coins, never silently substituted.",
            "gift_panel_update": "Excluded: gift panel/catalog content update, not treasure evidence.",
            "generic_numbers": "Never promoted to amount without a mapped protocol field.",
            "target_1000_candidates": "Exact 1000 values from arbitrary methods are diagnostic-only; compare their method/path/timing with a confirmed Envelope diamondCount=1000 event.",
            "cleanup_only": "A cleanup-only Envelope proves the lifecycle tail arrived; it does not prove the creation/amount frame was delivered.",
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("session", type=Path)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    report = analyze(args.session)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
        print(args.out)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
