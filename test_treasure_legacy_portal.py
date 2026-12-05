from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path

from treasure_forensics import legacy_portal_compat, decode_webcast_envelope, synthetic_envelope_payload, correlate_envelope_amount_state

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "collector.py"


def _load_helpers():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    names = {
        "_read_wire_varint", "_wire_fields", "_wire_first", "_wire_utf8",
        "_wire_int", "_wire_str", "_wire_text_strings", "_norm_proto_key",
        "_positive_int", "_embedded_envelope_wire_candidates", "_json_portal_candidates",
        "recover_portal_from_payload",
    }
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    ns = {
        "hashlib": hashlib, "json": json, "re": re,
        "forensic_legacy_portal_compat": legacy_portal_compat,
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SOURCE), "exec"), ns)
    return ns


def _vi(n):
    n = int(n); out = bytearray()
    while True:
        b = n & 0x7F; n >>= 7; out.append(b | (0x80 if n else 0))
        if not n: return bytes(out)


def _var(field, value): return _vi((field << 3) | 0) + _vi(value)
def _bytes(field, value):
    value = bytes(value); return _vi((field << 3) | 2) + _vi(len(value)) + value

def _str(field, value): return _bytes(field, str(value).encode("utf-8"))


def run():
    ns = _load_helpers(); recover = ns["recover_portal_from_payload"]
    eid = "8100000000000000003"
    info = (
        _str(1, eid) + _var(2, 4) + _str(4, "portal-sender")
        + _var(5, 600) + _var(6, 400) + _var(7, 1789379000)
        + _str(8, "123456789") + _str(11, "8100000000000000004")
    )
    payload = _bytes(9, _bytes(17, info))
    row = recover(payload, eid)
    assert row is not None
    assert row["business_type"] == 4
    assert row["treasure_pool_coins"] == 600
    assert row["recipient_count"] == 400
    assert row["total_spend_coins"] == 600  # conservative protocol interpretation
    assert row["legacy_portal_total_coins"] == 1000
    assert row["legacy_portal_semantics"] == "v2.21-v3.10_compat"

    # Explicit monetary JSON component is stronger than peopleCount compatibility.
    explicit = json.dumps({
        "envelope_id": eid, "business_type": 4,
        "treasure_pool_coins": 600, "promotion_coins": 400,
    }).encode("utf-8")
    erow = recover(explicit, eid)
    assert erow is not None
    assert erow["total_spend_coins"] == 1000
    assert erow["total_spend_source"] == "embedded_json_explicit_coin_components"

    # Generic nearby target=1000 remains forbidden.
    bad = json.dumps({"envelope_id": eid, "target": 1000}).encode("utf-8")
    assert recover(bad, eid) is None

    # A later cleanup cannot erase the old-compatible total, but two different
    # positive compatibility totals for the same exact ID must become a conflict.
    state = {}
    first = decode_webcast_envelope(synthetic_envelope_payload(envelope_id="LEGACY-STICKY", business_type=4, diamond_count=600, people_count=400, display=1))
    first, action = correlate_envelope_amount_state(state, first, source_msg_id="m1", observed_at="t1", mono=1.0)
    assert action == "observed" and first["legacy_portal_total_coins"] == 1000
    cleanup = decode_webcast_envelope(synthetic_envelope_payload(envelope_id="LEGACY-STICKY", business_type=4, diamond_count=None, people_count=None, display=2))
    cleanup, action = correlate_envelope_amount_state(state, cleanup, source_msg_id="m2", observed_at="t2", mono=2.0)
    assert action == "correlated" and cleanup["legacy_portal_total_coins"] == 1000
    changed = decode_webcast_envelope(synthetic_envelope_payload(envelope_id="LEGACY-STICKY", business_type=4, diamond_count=600, people_count=300, display=1))
    changed, action = correlate_envelope_amount_state(state, changed, source_msg_id="m3", observed_at="t3", mono=3.0)
    assert changed.get("legacy_portal_total_coins") is None
    assert changed.get("legacy_portal_conflict_values") == [900, 1000]

    return {"ok": True, "wire_legacy_total": row["legacy_portal_total_coins"], "explicit_json_total": erow["total_spend_coins"], "legacy_conflict": changed["legacy_portal_conflict_values"]}


if __name__ == "__main__":
    print(run())
