from collector_direct import _target_hits, _treasure_named
from treasure_forensics import synthetic_envelope_payload, target_integer_hits


def test_direct_exact_1000_nested_candidate_only():
    data = {"foo": {"bar": 1000}, "text": "x 1000 y", "other": 999}
    hits = _target_hits(data, 1000)
    paths = {h["path"] for h in hits}
    assert "$.foo.bar" in paths
    assert "$.text" in paths


def test_direct_treasure_named_detection():
    assert _treasure_named("envelope", {"x": 1})
    assert _treasure_named("misc", {"treasureBox": {"id": "1"}})


def test_wire_exact_1000_candidate_probe():
    payload = synthetic_envelope_payload(envelope_id="E1000", business_type=4, diamond_count=1000, people_count=3, display=1)
    probe = target_integer_hits(payload, targets=(1000,))
    assert probe["hit_count"] >= 1
