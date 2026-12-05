from __future__ import annotations

import copy
from datetime import datetime
from typing import Any, Iterable

VERSION = "3.17.1"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _iter_dicts(value: Any) -> Iterable[dict]:
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from _iter_dicts(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _iter_dicts(v)


def _pick_present(d: dict, *names: str):
    for name in names:
        if name in d:
            return d.get(name), True
    return None, False


def _pick_any(d: dict, *names: str, default=None):
    v, present = _pick_present(d, *names)
    return v if present else default


def _as_str(v: Any) -> str:
    if v in (None, ""):
        return ""
    return str(v)


def _as_int(v: Any):
    if v in (None, ""):
        return None
    try:
        return int(v)
    except Exception:
        return None


def find_envelope_container(data: Any) -> tuple[dict, dict]:
    """Return (event_root, envelope_info) from PirateTok decoded event JSON.

    PirateTok intentionally exposes decoded dictionaries and has changed minor naming
    conventions between languages/releases.  Do not bind the Collector to one spelling;
    retain exact presence and only normalize known Envelope fields.
    """
    if not isinstance(data, dict):
        return {}, {}

    # Prefer explicit envelope-info containers first.
    for d in _iter_dicts(data):
        for k in ("envelopeInfo", "envelope_info", "treasureBox", "treasure_box"):
            v = d.get(k)
            if isinstance(v, dict):
                return data, v

    # Fall back to a dict that itself carries an envelope identifier.
    for d in _iter_dicts(data):
        if any(k in d for k in ("envelopeId", "envelope_id", "treasureBoxId", "treasure_box_id")):
            return data, d
    return data, {}


def _common_dict(data: dict) -> dict:
    for d in _iter_dicts(data):
        for k in ("common", "commonMessageData", "common_message_data", "header"):
            v = d.get(k)
            if isinstance(v, dict):
                return v
    return {}


def _user_from_envelope(info: dict) -> dict | None:
    uid = _as_str(_pick_any(info, "sendUserId", "send_user_id", "senderUserId", "sender_user_id"))
    name = _as_str(_pick_any(info, "sendUserName", "send_user_name", "senderName", "sender_name"))
    if not uid and not name:
        return None
    return {
        "user_id": uid,
        "nickname": name,
        "display_id": "",
        "unique_id": "",
    }


def normalize_envelope_event(event_name: str, data: Any, target: str, room_id_hint: str = "", captured_at: str | None = None) -> dict | None:
    """Normalize a PirateTok treasure/envelope event into Collector schema 4.0.

    Crucially, absent numeric fields stay None.  A decoded default of zero is only kept
    when the key was actually present in PirateTok's dictionary.  This prevents another
    cleanup shell from masquerading as a real 0-coin treasure.
    """
    root, info = find_envelope_container(data)
    name_l = str(event_name or "").lower()
    if not info and not any(x in name_l for x in ("envelope", "treasure")):
        return None
    if not info:
        return None

    eid = _as_str(_pick_any(info, "envelopeId", "envelope_id", "treasureBoxId", "treasure_box_id"))
    if not eid:
        return None

    diamond_raw, diamond_present = _pick_present(info, "diamondCount", "diamond_count", "coins", "coinCount", "coin_count")
    people_raw, people_present = _pick_present(info, "peopleCount", "people_count", "recipientCount", "recipient_count")
    unpack_raw, unpack_present = _pick_present(info, "unpackAt", "unpack_at", "openAt", "open_at")
    business_raw, business_present = _pick_present(info, "businessType", "business_type")
    idc_raw, idc_present = _pick_present(info, "envelopeIdc", "envelope_idc")
    create_raw, create_present = _pick_present(info, "createAt", "create_at")
    room_raw, room_present = _pick_present(info, "roomId", "room_id")
    sender_id_raw, sender_id_present = _pick_present(info, "sendUserId", "send_user_id", "senderUserId", "sender_user_id")
    sender_name_raw, sender_name_present = _pick_present(info, "sendUserName", "send_user_name", "senderName", "sender_name")
    skin_raw, skin_present = _pick_present(info, "skinId", "skin_id")

    display_raw, display_present = _pick_present(root, "display", "envelopeDisplay", "envelope_display")
    display = _as_int(display_raw) if display_present else None
    if display == 2:
        lifecycle = "cleanup"
    elif display == 1:
        lifecycle = "create"
    else:
        lifecycle = "observed"

    diamond = _as_int(diamond_raw) if diamond_present else None
    people = _as_int(people_raw) if people_present else None
    unpack_at = _as_int(unpack_raw) if unpack_present else None
    business_type = _as_int(business_raw) if business_present else None
    room_id = _as_str(room_raw) if room_present else _as_str(room_id_hint)
    sender_id = _as_str(sender_id_raw) if sender_id_present else ""
    sender_name = _as_str(sender_name_raw) if sender_name_present else ""
    complete = diamond is not None and diamond > 0
    # Keep both interpretations in parallel. Public proto calls field #6 peopleCount,
    # while Collector v2.21-v3.10 historically displayed Portal field5+field6.
    # The latter is retained only as an explicitly-derived compatibility value.
    legacy_portal_total = (diamond + people) if (business_type == 4 and diamond is not None and diamond > 0 and people is not None and people > 0) else None

    common = _common_dict(root)
    upstream_msg_id = _as_str(_pick_any(common, "msgId", "msg_id", "messageId", "message_id"))
    create_time = _as_int(_pick_any(common, "createTime", "create_time"))

    business_kind = {
        1: "user_diamond",
        4: "portal",
    }.get(business_type, "")

    presence = {
        "diamond_count": bool(diamond_present),
        "people_count": bool(people_present),
        "unpack_at": bool(unpack_present),
        "business_type": bool(business_present),
        "envelope_idc": bool(idc_present),
        "create_at": bool(create_present),
        "room_id": bool(room_present),
        "sender_user_id": bool(sender_id_present),
        "sender_name": bool(sender_name_present),
        "skin_id": bool(skin_present),
        "display": bool(display_present),
    }

    envelope = {
        "envelope_id": eid,
        "business_type": business_type,
        "business_kind": business_kind,
        "envelope_idc": _as_str(idc_raw) if idc_present else "",
        "diamond_count": diamond,
        "people_count": people,
        # Do not invent Portal total/promotion math.  The operator's core KPI is the
        # actual treasure amount; keep source-provided diamond_count as that fact.
        "total_spend_coins": diamond if complete else None,
        "treasure_pool_coins": diamond if complete else None,
        "protocol_amount_coins": diamond if complete else None,
        "promotion_coins": None,
        "recipient_count": people,
        "legacy_portal_total_coins": legacy_portal_total,
        "legacy_portal_pool_component": diamond if legacy_portal_total is not None else None,
        "legacy_portal_aux_component": people if legacy_portal_total is not None else None,
        "legacy_portal_aux_source": "field6_people_count" if legacy_portal_total is not None else None,
        "legacy_portal_total_derived": bool(legacy_portal_total is not None),
        "legacy_portal_semantics": "v2.21-v3.10_compat" if legacy_portal_total is not None else None,
        "legacy_portal_confidence": "compatibility_not_protocol_money_proof" if legacy_portal_total is not None else None,
        "unpack_at": unpack_at,
        "create_at": _as_str(create_raw) if create_present else "",
        "sender_user_id": sender_id,
        "sender_name": sender_name,
        "room_id": room_id,
        "skin_id": _as_int(skin_raw) if skin_present else None,
        "follow_show_status": None,
        "display": display,
        "event_class": f"PirateTok:{event_name}",
        "common_method": "WebcastEnvelopeMessage",
        "lifecycle": lifecycle,
        "lifecycle_source": "piratetok_display" if display_present else "piratetok_observation",
        "delivery_state": "direct_amount_observed" if complete else "direct_partial_observation",
        "complete": bool(complete),
        "source_gap": not bool(complete),
        "incomplete_reason": "" if complete else "PirateTok observation did not contain a positive treasure amount",
        "field_presence": presence,
        "amount_source": "piratetok-live-py" if complete else "",
        "amount_band": ("exact_1000" if diamond == 1000 else "over_1000" if (diamond is not None and diamond > 1000) else "below_1000" if complete else "unknown"),
        "amount_exact_1000": diamond == 1000,
        "amount_at_least_1000": bool(diamond is not None and diamond >= 1000),
        "upstream_msg_id": upstream_msg_id,
        "raw_source": copy.deepcopy(info),
    }
    user = _user_from_envelope(info)
    captured_at = captured_at or _now_iso()

    # Deliberately do not expose upstream_msg_id as top-level msg_id for this adapter.
    # Cross-implementation msg-id semantics are not assumed identical.  Treasure entity
    # identity is envelope_id + room_id, while the raw upstream id remains preserved above.
    return {
        "schema_version": "4.0",
        "collector_version": VERSION,
        "collector_session_id": "",
        "source": "direct",
        "captured_at": captured_at,
        "target": target,
        "room_id": room_id,
        "msg_id": "",
        "create_time": create_time,
        "kind": "treasure_box",
        "structured": {
            "type": "treasure_box",
            "event_subtype": "envelope",
            "user": user,
            "message": "Treasure" if business_type != 4 else "Portal",
            "treasure_box": copy.deepcopy(envelope),
            "envelope": copy.deepcopy(envelope),
        },
        "raw_event_class": f"PirateTok:{event_name}",
        "source_transport": {
            "library": "piratetok-live-py",
            "mode": "direct_wss",
        },
    }
