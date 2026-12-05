from __future__ import annotations

from treasure_forensics import (
    classify_method, decode_webcast_envelope, profile_payload, synthetic_envelope_payload,
    correlate_envelope_amount_state, target_integer_hits, amount_band,
)


def run():
    assert classify_method("WebcastGiftPanelUpdateMessage")["treasure_related"] is False
    assert classify_method("WebcastEnvelopeMessage")["treasure_related"] is True

    p = synthetic_envelope_payload(envelope_id="E1000", business_type=4, diamond_count=1000, people_count=10, display=1)
    env = decode_webcast_envelope(p)
    assert env and env["envelope_id"] == "E1000"
    assert env["diamond_count"] == 1000
    assert env["treasure_pool_coins"] == 1000
    assert env["total_spend_coins"] == 1000  # never 1000 + peopleCount
    assert env["recipient_count"] == 10
    assert env["promotion_coins"] is None
    assert env["legacy_portal_total_coins"] == 1010
    assert env["legacy_portal_semantics"] == "v2.21-v3.10_compat"
    assert env["lifecycle"] == "sent"
    assert env["complete"] is True
    assert env["amount_exact_1000"] is True and env["amount_band"] == "exact_1000"
    assert amount_band(999) == "below_1000" and amount_band(1001) == "over_1000"
    hit = target_integer_hits(p, targets=(1000,))
    assert hit["hit_count"] >= 1 and any(x["value"] == 1000 for x in hit["hits"])

    missing_sent = synthetic_envelope_payload(envelope_id="E-MISSING", business_type=4, diamond_count=None, people_count=12, display=1)
    me = decode_webcast_envelope(missing_sent)
    assert me and me["lifecycle"] == "sent"
    assert me["recipient_count"] == 12
    assert me["complete"] is False
    assert me["source_gap"] is True
    assert me["delivery_state"] == "envelope_amount_not_observed"

    legacy_payload = synthetic_envelope_payload(envelope_id="E-LEGACY-1000", business_type=4, diamond_count=600, people_count=400, display=1)
    legacy_env = decode_webcast_envelope(legacy_payload)
    assert legacy_env["diamond_count"] == 600
    assert legacy_env["recipient_count"] == 400
    assert legacy_env["total_spend_coins"] == 600
    assert legacy_env["legacy_portal_total_coins"] == 1000
    assert legacy_env["legacy_portal_total_derived"] is True

    cleanup = synthetic_envelope_payload(envelope_id="E1000", business_type=4, diamond_count=None, people_count=None, display=2)
    ce = decode_webcast_envelope(cleanup)
    assert ce and ce["lifecycle"] == "cleanup"
    assert ce["diamond_count"] is None
    assert ce["total_spend_coins"] is None
    assert ce["source_gap"] is True
    assert ce["complete"] is False

    state = {}
    first = dict(env)
    first, action = correlate_envelope_amount_state(state, first, source_msg_id="m-create", observed_at="t1", mono=1.0)
    assert action == "observed" and state["E1000"]["amount"] == 1000
    later = dict(ce)
    later, action = correlate_envelope_amount_state(state, later, source_msg_id="m-cleanup", observed_at="t2", mono=2.0)
    assert action == "correlated"
    assert later["diamond_count"] == 1000 and later["payload_amount_present"] is False
    assert later["amount_evidence_msg_id"] == "m-create"
    assert later["source_observation"]["diamond_count"] is None
    assert "display" in later["observation_delta"]["changed_fields"]
    assert later["amount_exact_1000"] is True  # final correlated fact is 1000; source_observation still proves payload lacked it

    legacy_state = {}
    first_legacy, action = correlate_envelope_amount_state(legacy_state, dict(legacy_env), source_msg_id="legacy-create", observed_at="t1", mono=1.0)
    assert action == "observed" and first_legacy["legacy_portal_total_coins"] == 1000
    legacy_cleanup = decode_webcast_envelope(synthetic_envelope_payload(envelope_id="E-LEGACY-1000", business_type=4, diamond_count=None, people_count=None, display=2))
    legacy_cleanup, action = correlate_envelope_amount_state(legacy_state, legacy_cleanup, source_msg_id="legacy-cleanup", observed_at="t2", mono=2.0)
    assert action == "correlated"
    assert legacy_cleanup["diamond_count"] == 600
    assert legacy_cleanup["legacy_portal_total_coins"] == 1000

    conflict_env = dict(env)
    conflict_env["diamond_count"] = conflict_env["treasure_pool_coins"] = conflict_env["total_spend_coins"] = 600
    conflict_env, action = correlate_envelope_amount_state(state, conflict_env, source_msg_id="m-conflict", observed_at="t3", mono=3.0)
    assert action == "conflict" and conflict_env["amount_conflict"] is True
    after_conflict = dict(ce)
    after_conflict, action = correlate_envelope_amount_state(state, after_conflict, source_msg_id="m-after", observed_at="t4", mono=4.0)
    assert action == "conflict_blocked"
    assert after_conflict["diamond_count"] is None and after_conflict["complete"] is False

    prof = profile_payload(p)
    assert prof["payload_size_bytes"] == len(p)
    assert "warning" in prof
    return {"ok": True, "positive": env, "cleanup": ce}


if __name__ == "__main__":
    print(run())
