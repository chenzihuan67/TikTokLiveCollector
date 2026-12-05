from __future__ import annotations

"""Schema-light TikTok treasure-box wire forensics.

This module deliberately separates *evidence* from *business facts*:
- known Envelope fields may be decoded into analytical candidates;
- unknown payloads are profiled only for diagnostics;
- numbers discovered by generic protobuf walking are NEVER promoted to box amounts.

It has no TikTokLive dependency so it can also replay historical evidence offline.
"""

import base64
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Iterable

TREASURE_METHOD_TOKENS = ("envelope", "treasure", "luckybox", "lucky_box", "redpacket", "red_envelope")
KNOWN_NON_TREASURE_METHODS = {
    "WebcastGiftPanelUpdateMessage": "gift_panel_catalog_update",
}


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while pos < len(data) and shift <= 63:
        b = data[pos]
        pos += 1
        value |= (b & 0x7F) << shift
        if not (b & 0x80):
            return value, pos
        shift += 7
    raise ValueError("invalid/truncated varint")


def wire_fields(data: bytes, *, max_fields: int = 10000) -> list[tuple[int, int, Any]]:
    """Parse protobuf wire fields without a .proto schema.

    Unknown/unsupported groups are treated as a parse stop rather than guessed through.
    """
    data = bytes(data or b"")
    out: list[tuple[int, int, Any]] = []
    pos = 0
    while pos < len(data) and len(out) < max_fields:
        try:
            key, pos = _read_varint(data, pos)
            field_no, wt = key >> 3, key & 7
            if field_no <= 0:
                break
            if wt == 0:
                value, pos = _read_varint(data, pos)
            elif wt == 1:
                if pos + 8 > len(data):
                    break
                value = data[pos:pos + 8]
                pos += 8
            elif wt == 2:
                size, pos = _read_varint(data, pos)
                if size < 0 or pos + size > len(data):
                    break
                value = data[pos:pos + size]
                pos += size
            elif wt == 5:
                if pos + 4 > len(data):
                    break
                value = data[pos:pos + 4]
                pos += 4
            else:
                break
            out.append((field_no, wt, value))
        except Exception:
            break
    return out


def wire_first(fields: Iterable[tuple[int, int, Any]], field_no: int, wire_type: int | None = None, default=None):
    for fno, wt, value in fields:
        if fno == field_no and (wire_type is None or wt == wire_type):
            return value
    return default


def wire_int(fields, field_no: int, default=None):
    value = wire_first(fields, field_no, 0, default)
    try:
        return int(value) if value is not None else default
    except Exception:
        return default


def wire_utf8(value) -> str | None:
    if not isinstance(value, (bytes, bytearray, memoryview)):
        return None
    try:
        text = bytes(value).decode("utf-8").strip("\x00")
    except Exception:
        return None
    return text or None


def wire_str(fields, field_no: int, default=None):
    return wire_utf8(wire_first(fields, field_no, 2, None)) or default


def classify_method(method: str | None) -> dict[str, Any]:
    method = str(method or "")
    low = method.lower()
    if method in KNOWN_NON_TREASURE_METHODS:
        return {"class": KNOWN_NON_TREASURE_METHODS[method], "treasure_related": False, "analytical": False}
    if method == "WebcastEnvelopeMessage":
        return {"class": "envelope", "treasure_related": True, "analytical": True}
    if "envelopeportal" in low:
        return {"class": "envelope_portal_lifecycle", "treasure_related": True, "analytical": False}
    if any(token in low for token in TREASURE_METHOD_TOKENS):
        return {"class": "unknown_treasure_named", "treasure_related": True, "analytical": False}
    if method == "WebcastInRoomBannerMessage":
        return {"class": "room_banner", "treasure_related": False, "analytical": False}
    return {"class": "other", "treasure_related": False, "analytical": False}


def envelope_lifecycle(display: Any) -> str:
    try:
        d = int(display)
    except Exception:
        d = None
    if d == 1:
        return "sent"
    if d == 2:
        return "cleanup"
    return "update"


def decode_webcast_envelope(payload: bytes, outer_msg_id=None) -> dict[str, Any] | None:
    """Decode stable WebcastEnvelopeMessage / EnvelopeInfo fields conservatively.

    Public schemas name field #5 ``diamondCount`` and field #6 ``peopleCount``.
    Consequently, amount is field #5; field #6 is retained as recipient/people count.
    We never add the two fields together.
    """
    raw = bytes(payload or b"")
    if not raw:
        return None
    top = wire_fields(raw)
    common_blob = wire_first(top, 1, 2, b"")
    env_blob = wire_first(top, 2, 2, b"")
    if not env_blob:
        return None
    common = wire_fields(common_blob)
    env = wire_fields(env_blob)

    method = wire_str(common, 1)
    common_msg_id = wire_int(common, 2)
    common_room_id = wire_int(common, 3)
    common_create_time = wire_int(common, 4)

    envelope_id = wire_str(env, 1)
    business_type = wire_int(env, 2)
    diamond_count = wire_int(env, 5)
    people_count = wire_int(env, 6)
    display = wire_int(top, 3)
    identity_ok = bool(envelope_id) or method == "WebcastEnvelopeMessage"
    semantic_ok = business_type is not None or diamond_count is not None or people_count is not None or display is not None
    if not (identity_ok and semantic_ok):
        return None

    business_kind = {
        1: "user_diamond",
        4: "portal",
        19: "super_fan_box",
    }.get(business_type, "other")
    lifecycle = envelope_lifecycle(display)
    present = {
        "envelope_id": wire_first(env, 1, 2, None) is not None,
        "business_type": wire_first(env, 2, 0, None) is not None,
        "diamond_count": wire_first(env, 5, 0, None) is not None,
        "people_count": wire_first(env, 6, 0, None) is not None,
        "display": wire_first(top, 3, 0, None) is not None,
    }
    amount = diamond_count if isinstance(diamond_count, int) and diamond_count > 0 else None
    legacy_compat = legacy_portal_compat(business_type, diamond_count, people_count)
    result = {
        "envelope_id": envelope_id,
        "business_type": business_type,
        "business_kind": business_kind,
        "envelope_idc": wire_str(env, 3),
        "diamond_count": diamond_count,
        "people_count": people_count,
        "total_spend_coins": amount,
        "treasure_pool_coins": amount,
        "protocol_amount_coins": amount,
        "promotion_coins": None,
        "recipient_count": people_count,
        **legacy_compat,
        "unpack_at": wire_int(env, 7),
        "sender_user_id": wire_str(env, 8),
        "sender_name": wire_str(env, 4),
        "create_at": wire_str(env, 10),
        "room_id": wire_str(env, 11) or (str(common_room_id) if common_room_id not in (None, 0) else None),
        "follow_show_status": wire_int(env, 12),
        "skin_id": wire_int(env, 13),
        "display": display,
        "lifecycle": lifecycle,
        "lifecycle_source": "wire_display",
        "event_class": "WireEnvelopeFallbackEvent",
        "common_method": method or "WebcastEnvelopeMessage",
        "field_presence": present,
        "amount_observed": amount is not None,
        "amount_source": "envelope_info.diamond_count" if amount is not None else None,
        "amount_band": amount_band(amount),
        "amount_exact_1000": amount == 1000,
        "amount_at_least_1000": bool(amount is not None and amount >= 1000),
        "wire_fallback": True,
        "wire_payload_sha256": hashlib.sha256(raw).hexdigest(),
        "wire_payload_size_bytes": len(raw),
        "wire_common_msg_id": str(common_msg_id) if common_msg_id not in (None, 0) else None,
        "wire_outer_msg_id": str(outer_msg_id) if outer_msg_id not in (None, "", 0) else None,
        "wire_common_create_time": common_create_time,
    }
    if amount is None:
        if lifecycle == "cleanup":
            delivery_state = "upstream_cleanup_only"
            reason = "Cleanup payload contains no positive diamondCount; a creation payload with amount was not established."
        else:
            delivery_state = "envelope_amount_not_observed"
            reason = "Envelope payload contains no positive diamondCount; amount remains unknown."
        result.update({
            "delivery_state": delivery_state,
            "complete": False,
            "source_gap": True,
            "incomplete_reason": reason,
        })
    else:
        result.update({"delivery_state": "normal", "complete": True, "source_gap": False, "incomplete_reason": ""})
    return result


def positive_int(value: Any) -> int | None:
    try:
        n = int(value)
    except Exception:
        return None
    return n if n > 0 else None


def legacy_portal_compat(business_type: Any, pool_value: Any, aux_value: Any, *, aux_source: str = "field6_people_count") -> dict[str, Any]:
    """Reproduce the v2.21-v3.10 Portal total as an explicit compatibility fact.

    Historical Collector releases treated EnvelopeInfo field #6 as a Portal
    promotion/reach coin component and displayed ``field5 + field6``. Public
    schemas label field #6 as peopleCount, so v3.15.2 does NOT overwrite the
    conservative protocol amount with this arithmetic. Instead it keeps the old
    result in separate, visibly-derived fields.
    """
    try:
        biz = int(business_type) if business_type not in (None, "") else None
    except Exception:
        biz = None
    pool = positive_int(pool_value)
    aux = positive_int(aux_value)
    if biz != 4 or pool is None or aux is None:
        return {}
    return {
        "legacy_portal_total_coins": int(pool + aux),
        "legacy_portal_pool_component": int(pool),
        "legacy_portal_aux_component": int(aux),
        "legacy_portal_aux_source": str(aux_source or "field6_people_count"),
        "legacy_portal_total_derived": True,
        "legacy_portal_semantics": "v2.21-v3.10_compat",
        "legacy_portal_confidence": "compatibility_not_protocol_money_proof",
    }


def amount_band(value: Any) -> str:
    """Stable operator-facing amount tier; never infers a missing amount."""
    n = positive_int(value)
    if n is None:
        return "unknown"
    if n == 1000:
        return "exact_1000"
    if n > 1000:
        return "over_1000"
    return "below_1000"


def envelope_observation_snapshot(env: dict[str, Any]) -> dict[str, Any]:
    """Capture source-observed lifecycle fields before same-ID correlation fills gaps."""
    keys = (
        "business_type", "business_kind", "diamond_count", "people_count",
        "unpack_at", "create_at", "sender_user_id", "sender_name",
        "room_id", "skin_id", "follow_show_status", "display", "lifecycle",
        "common_method",
    )
    out = {k: env.get(k) for k in keys}
    out["field_presence"] = dict(env.get("field_presence") or {})
    amount = positive_int(env.get("diamond_count"))
    out["amount_band"] = amount_band(amount)
    out["amount_exact_1000"] = amount == 1000
    out["amount_at_least_1000"] = bool(amount is not None and amount >= 1000)
    return out


def observation_delta(previous: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    """Compact before/after diff for one TreasureBoxID lifecycle."""
    if not isinstance(previous, dict):
        return {"first_observation": True, "changed_fields": []}
    changed = []
    before = {}
    after = {}
    keys = sorted(set(previous) | set(current))
    for key in keys:
        if previous.get(key) != current.get(key):
            changed.append(key)
            before[key] = previous.get(key)
            after[key] = current.get(key)
    return {"first_observation": False, "changed_fields": changed, "before": before, "after": after}


def target_integer_hits(payload: bytes, *, targets: Iterable[int] = (1000,), max_depth: int = 6, max_nodes: int = 1600) -> dict[str, Any]:
    """Find exact diagnostic integer/text targets in an arbitrary protobuf payload.

    These hits are *forensic candidates only*. They are never promoted to treasure amount
    unless a mapped Envelope amount field independently establishes that fact.
    """
    wanted = {int(x) for x in targets}
    raw = bytes(payload or b"")
    hits: list[dict[str, Any]] = []
    nodes = 0

    def walk(blob: bytes, path: str, depth: int):
        nonlocal nodes
        if depth > max_depth or nodes >= max_nodes:
            return
        for fno, wt, value in wire_fields(blob, max_fields=max_nodes):
            if nodes >= max_nodes:
                break
            nodes += 1
            p = f"{path}.{fno}" if path else str(fno)
            if wt == 0:
                iv = int(value)
                if iv in wanted and len(hits) < 80:
                    hits.append({"path": p, "wire_type": 0, "value": iv, "kind": "varint"})
            elif wt == 2:
                b = bytes(value)
                text = wire_utf8(b)
                if text:
                    for target in wanted:
                        if re.search(rf"(?<![0-9A-Za-z]){re.escape(str(target))}(?![0-9A-Za-z])", text) and len(hits) < 80:
                            hits.append({"path": p, "wire_type": 2, "value": target, "kind": "utf8", "text": text[:300]})
                if depth < max_depth and _looks_like_nested_message(b):
                    walk(b, p, depth + 1)

    walk(raw, "", 0)
    return {
        "targets": sorted(wanted),
        "hits": hits,
        "hit_count": len(hits),
        "profile_truncated": nodes >= max_nodes,
        "warning": "Diagnostic-only generic hits; never treat as treasure amount without mapped Envelope evidence.",
    }


def correlate_envelope_amount_state(state_by_id: dict[str, dict], env: dict[str, Any], *,
                                    source_msg_id=None, observed_at=None, mono=None) -> tuple[dict[str, Any], str]:
    """Correlate same-ID lifecycle amounts without hiding conflicts.

    Returns ``(env, action)`` where action is observed / duplicate / correlated /
    conflict / conflict_blocked / unchanged. Only positive mapped amount fields count.
    A conflict means later amount-less lifecycle rows stay amount-less.
    """
    if not isinstance(env, dict):
        return env, "unchanged"
    eid = str(env.get("envelope_id") or "").strip()
    if not eid:
        return env, "unchanged"
    amount = positive_int(env.get("diamond_count")) or positive_int(env.get("treasure_pool_coins")) or positive_int(env.get("total_spend_coins"))
    compat = legacy_portal_compat(env.get("business_type"), env.get("diamond_count") or env.get("treasure_pool_coins"), env.get("people_count"))
    if compat:
        for key, value in compat.items():
            env.setdefault(key, value)
    legacy_total = positive_int(env.get("legacy_portal_total_coins"))
    prior = state_by_id.get(eid) if isinstance(state_by_id.get(eid), dict) else None
    source_observation = envelope_observation_snapshot(env)
    delta = observation_delta(prior.get("last_observation") if prior else None, source_observation)
    env["source_observation"] = source_observation
    env["observation_delta"] = delta
    env["amount_band"] = amount_band(amount)
    env["amount_exact_1000"] = amount == 1000
    env["amount_at_least_1000"] = bool(amount is not None and amount >= 1000)
    observation_count = int((prior or {}).get("observation_count") or 0) + 1
    lifecycle_history = list((prior or {}).get("observed_lifecycles") or [])
    lifecycle_now = str(env.get("lifecycle") or "")
    if lifecycle_now and lifecycle_now not in lifecycle_history:
        lifecycle_history.append(lifecycle_now)
    if amount is not None:
        values = set()
        if prior:
            for v in prior.get("amount_values") or []:
                pv = positive_int(v)
                if pv is not None:
                    values.add(pv)
            pv = positive_int(prior.get("amount"))
            if pv is not None:
                values.add(pv)
        values.add(int(amount))
        conflict = len(values) > 1
        legacy_values = set()
        if prior:
            for v in prior.get("legacy_portal_values") or []:
                pv = positive_int(v)
                if pv is not None:
                    legacy_values.add(pv)
            pv = positive_int(prior.get("legacy_portal_total_coins"))
            if pv is not None:
                legacy_values.add(pv)
        if legacy_total is not None:
            legacy_values.add(int(legacy_total))
        legacy_conflict = len(legacy_values) > 1
        legacy_effective = next(iter(legacy_values)) if len(legacy_values) == 1 else None
        state = {
            "amount": (int(amount) if not conflict else None),
            "amount_values": sorted(values),
            "amount_conflict": conflict,
            "people_count": env.get("people_count"),
            "business_type": env.get("business_type"),
            "source_msg_id": str(source_msg_id or env.get("wire_common_msg_id") or "") or None,
            "payload_sha256": env.get("wire_payload_sha256"),
            "observed_at": observed_at,
            "mono": mono,
            "amount_source": env.get("amount_source") or "envelope_info.diamond_count",
            "legacy_portal_total_coins": legacy_effective,
            "legacy_portal_values": sorted(legacy_values),
            "legacy_portal_conflict": legacy_conflict,
            "legacy_portal_semantics": env.get("legacy_portal_semantics") or (prior or {}).get("legacy_portal_semantics"),
            "legacy_portal_aux_source": env.get("legacy_portal_aux_source") or (prior or {}).get("legacy_portal_aux_source"),
            "last_observation": source_observation,
            "observation_count": observation_count,
            "observed_lifecycles": lifecycle_history,
            "last_observation_delta": delta,
        }
        if prior and not conflict and positive_int(prior.get("amount")) == amount:
            # Preserve the earliest exact evidence pointer for stable provenance.
            state["source_msg_id"] = prior.get("source_msg_id") or state["source_msg_id"]
            state["payload_sha256"] = prior.get("payload_sha256") or state["payload_sha256"]
            state["observed_at"] = prior.get("observed_at") or state["observed_at"]
        state_by_id[eid] = state
        env["amount_observed"] = True
        env["amount_source"] = env.get("amount_source") or "envelope_info.diamond_count"
        env["payload_amount_present"] = True
        if legacy_conflict:
            env["legacy_portal_conflict_values"] = sorted(legacy_values)
            env.pop("legacy_portal_total_coins", None)
        elif legacy_effective is not None:
            env["legacy_portal_total_coins"] = int(legacy_effective)
        if conflict:
            env["amount_conflict"] = True
            env["amount_conflict_values"] = sorted(values)
            return env, "conflict"
        return env, "duplicate" if prior and positive_int(prior.get("amount")) == amount else "observed"

    if not prior:
        state_by_id[eid] = {
            "amount": None, "amount_values": [], "amount_conflict": False,
            "people_count": env.get("people_count"), "business_type": env.get("business_type"),
            "source_msg_id": str(source_msg_id or env.get("wire_common_msg_id") or "") or None,
            "payload_sha256": env.get("wire_payload_sha256"), "observed_at": observed_at, "mono": mono,
            "amount_source": None,
            "legacy_portal_total_coins": legacy_total,
            "legacy_portal_values": [int(legacy_total)] if legacy_total is not None else [],
            "legacy_portal_conflict": False,
            "legacy_portal_semantics": env.get("legacy_portal_semantics"),
            "legacy_portal_aux_source": env.get("legacy_portal_aux_source"),
            "last_observation": source_observation,
            "observation_count": observation_count, "observed_lifecycles": lifecycle_history,
            "last_observation_delta": delta,
        }
        return env, "unchanged"
    if legacy_total is not None:
        legacy_values = {positive_int(v) for v in (prior.get("legacy_portal_values") or [])}
        legacy_values = {v for v in legacy_values if v is not None}
        prior_legacy = positive_int(prior.get("legacy_portal_total_coins"))
        if prior_legacy is not None:
            legacy_values.add(prior_legacy)
        legacy_values.add(int(legacy_total))
        prior["legacy_portal_values"] = sorted(legacy_values)
        prior["legacy_portal_conflict"] = len(legacy_values) > 1
        if len(legacy_values) == 1:
            prior["legacy_portal_total_coins"] = int(next(iter(legacy_values)))
            prior["legacy_portal_semantics"] = env.get("legacy_portal_semantics") or prior.get("legacy_portal_semantics")
            prior["legacy_portal_aux_source"] = env.get("legacy_portal_aux_source") or prior.get("legacy_portal_aux_source")
            prior.pop("legacy_portal_conflict_values", None)
        else:
            prior["legacy_portal_total_coins"] = None
            prior["legacy_portal_conflict_values"] = sorted(legacy_values)
    prior["last_observation"] = source_observation
    prior["observation_count"] = observation_count
    prior["observed_lifecycles"] = lifecycle_history
    prior["last_observation_delta"] = delta
    prior["mono"] = mono
    prior["observed_at"] = observed_at
    state_by_id[eid] = prior
    if prior.get("amount_conflict") or len({positive_int(v) for v in (prior.get("amount_values") or []) if positive_int(v) is not None}) > 1:
        env["amount_conflict"] = True
        env["amount_conflict_values"] = list(prior.get("amount_values") or [])
        env["source_gap"] = True
        env["complete"] = False
        env["incomplete_reason"] = "Prior lifecycle observations contain conflicting positive amounts; amount was not propagated."
        return env, "conflict_blocked"

    prior_amount = positive_int(prior.get("amount"))
    if prior_amount is None:
        return env, "unchanged"
    env["diamond_count"] = prior_amount
    env["treasure_pool_coins"] = prior_amount
    env["total_spend_coins"] = prior_amount
    prior_legacy = None if prior.get("legacy_portal_conflict") else positive_int(prior.get("legacy_portal_total_coins"))
    if prior.get("legacy_portal_conflict"):
        env["legacy_portal_conflict_values"] = list(prior.get("legacy_portal_values") or prior.get("legacy_portal_conflict_values") or [])
        env.pop("legacy_portal_total_coins", None)
    if prior_legacy is not None:
        env["legacy_portal_total_coins"] = prior_legacy
        env["legacy_portal_total_derived"] = True
        env["legacy_portal_semantics"] = prior.get("legacy_portal_semantics") or "v2.21-v3.10_compat"
        env["legacy_portal_aux_source"] = prior.get("legacy_portal_aux_source") or "field6_people_count"
    if env.get("people_count") is None and prior.get("people_count") is not None:
        env["people_count"] = prior.get("people_count")
        env["recipient_count"] = prior.get("people_count")
    env["amount_observed"] = True
    env["amount_source"] = "correlated_prior_envelope"
    env["amount_band"] = amount_band(prior_amount)
    env["amount_exact_1000"] = prior_amount == 1000
    env["amount_at_least_1000"] = prior_amount >= 1000
    env["amount_evidence_msg_id"] = prior.get("source_msg_id")
    env["amount_evidence_payload_sha256"] = prior.get("payload_sha256")
    env["payload_amount_present"] = False
    env["delivery_state"] = "cleanup_correlated_to_prior_creation" if str(env.get("lifecycle") or "") == "cleanup" else "lifecycle_correlated_to_prior_amount"
    env["complete"] = True
    env["source_gap"] = False
    env.pop("incomplete_reason", None)
    return env, "correlated"


def _looks_like_nested_message(blob: bytes) -> bool:
    if not blob or len(blob) > 512 * 1024:
        return False
    fields = wire_fields(blob, max_fields=256)
    if not fields:
        return False
    # A plausible nested message should parse at least one field and consume enough structure.
    return all(0 < fno < 1_000_000 and wt in {0, 1, 2, 5} for fno, wt, _ in fields[:16])


def profile_payload(payload: bytes, *, max_depth: int = 5, max_nodes: int = 800) -> dict[str, Any]:
    """Build a bounded schema-less profile for diagnostics only."""
    raw = bytes(payload or b"")
    text_values: list[dict[str, Any]] = []
    integer_values: list[dict[str, Any]] = []
    id_candidates: list[dict[str, Any]] = []
    field_paths = Counter()
    nodes = 0

    def walk(blob: bytes, path: str, depth: int):
        nonlocal nodes
        if depth > max_depth or nodes >= max_nodes:
            return
        for fno, wt, value in wire_fields(blob, max_fields=max_nodes):
            if nodes >= max_nodes:
                break
            nodes += 1
            p = f"{path}.{fno}" if path else str(fno)
            field_paths[p] += 1
            if wt == 0:
                iv = int(value)
                if len(integer_values) < 120:
                    integer_values.append({"path": p, "value": iv})
            elif wt == 2:
                b = bytes(value)
                text = wire_utf8(b)
                if text and len(text) <= 500 and (text.isprintable() or any(ord(c) > 127 for c in text)):
                    if len(text_values) < 80:
                        text_values.append({"path": p, "text": text})
                    for m in re.finditer(r"(?<!\d)(\d{12,24})(?!\d)", text):
                        if len(id_candidates) < 40:
                            id_candidates.append({"path": p, "value": m.group(1), "source": "utf8"})
                if depth < max_depth and _looks_like_nested_message(b):
                    walk(b, p, depth + 1)

    walk(raw, "", 0)
    return {
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "payload_size_bytes": len(raw),
        "field_path_count": len(field_paths),
        "field_paths": dict(field_paths.most_common(160)),
        "texts": text_values,
        "integers": integer_values,
        "id_candidates": id_candidates,
        "profile_truncated": nodes >= max_nodes,
        "warning": "Generic integers are forensic hints only and MUST NOT be interpreted as treasure amount without a protocol field mapping.",
    }


def decode_wire_row(row: dict[str, Any], payload: bytes | None = None) -> dict[str, Any]:
    method = str(row.get("method") or "")
    if payload is None:
        b64 = row.get("payload_b64")
        try:
            payload = base64.b64decode(b64) if b64 else b""
        except Exception:
            payload = b""
    cls = classify_method(method)
    out = {
        "t": row.get("t"), "source": row.get("source"), "method": method,
        "msg_id": row.get("msg_id"), "payload_sha256": row.get("payload_sha256"),
        "payload_size_bytes": row.get("payload_size_bytes"), **cls,
    }
    if method == "WebcastEnvelopeMessage":
        out["envelope"] = decode_webcast_envelope(payload or b"", outer_msg_id=row.get("msg_id"))
    elif cls["treasure_related"]:
        out["profile"] = profile_payload(payload or b"", max_depth=4, max_nodes=400)
    return out


def summarize_rows(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    methods = Counter()
    classified = Counter()
    envelopes: list[dict[str, Any]] = []
    excluded_panel = 0
    for row in rows:
        method = str(row.get("method") or "")
        methods[method or "(empty)"] += 1
        cls = classify_method(method)
        classified[cls["class"]] += 1
        if cls["class"] == "gift_panel_catalog_update":
            excluded_panel += 1
        env = row.get("envelope")
        if isinstance(env, dict):
            envelopes.append(env)
    positive = [e for e in envelopes if isinstance(e.get("diamond_count"), int) and e.get("diamond_count", 0) > 0]
    cleanup_missing = [e for e in envelopes if e.get("lifecycle") == "cleanup" and not (isinstance(e.get("diamond_count"), int) and e.get("diamond_count", 0) > 0)]
    return {
        "method_counts": dict(methods.most_common()),
        "class_counts": dict(classified.most_common()),
        "envelope_count": len(envelopes),
        "positive_amount_envelope_count": len(positive),
        "cleanup_without_amount_count": len(cleanup_missing),
        "gift_panel_updates_excluded_from_treasure": excluded_panel,
        "envelopes": envelopes,
    }


def synthetic_envelope_payload(*, envelope_id: str = "ENV-TEST", business_type: int = 4,
                               diamond_count: int | None = None, people_count: int | None = None,
                               display: int = 1, msg_id: int = 123, room_id: int = 456) -> bytes:
    """Tiny test encoder for stable fields; not used by runtime collection."""
    def enc_varint(v: int) -> bytes:
        v = int(v)
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            if v:
                out.append(b | 0x80)
            else:
                out.append(b)
                return bytes(out)
    def key(n: int, wt: int) -> bytes:
        return enc_varint((n << 3) | wt)
    def vint(n: int, v: int) -> bytes:
        return key(n, 0) + enc_varint(v)
    def blob(n: int, b: bytes) -> bytes:
        return key(n, 2) + enc_varint(len(b)) + b
    def text(n: int, s: str) -> bytes:
        return blob(n, s.encode())

    common = text(1, "WebcastEnvelopeMessage") + vint(2, msg_id) + vint(3, room_id)
    env = text(1, envelope_id) + vint(2, business_type)
    if diamond_count is not None:
        env += vint(5, diamond_count)
    if people_count is not None:
        env += vint(6, people_count)
    return blob(1, common) + blob(2, env) + vint(3, display)
