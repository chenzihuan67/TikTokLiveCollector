from __future__ import annotations

import base64
import json
import tempfile
from pathlib import Path

from collector_tikfinity import normalize_treasure
from piratetok_adapter import normalize_envelope_event
from treasure_forensics import decode_webcast_envelope, synthetic_envelope_payload
from treasure_replay import analyze


def _enc_varint(n: int) -> bytes:
    out = bytearray()
    n = int(n)
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _var(field: int, value: int) -> bytes:
    return _enc_varint((field << 3) | 0) + _enc_varint(value)


def _bytes(field: int, payload: bytes) -> bytes:
    return _enc_varint((field << 3) | 2) + _enc_varint(len(payload)) + payload


def portal_payload(eid='E1000', pool=600, aux=400, display=1) -> bytes:
    common = _bytes(1, b'WebcastEnvelopeMessage') + _var(2, 123) + _var(3, 456)
    env = _bytes(1, eid.encode()) + _var(2, 4) + _var(5, pool) + _var(6, aux)
    return _bytes(1, common) + _bytes(2, env) + _var(3, display)


def test_protocol_and_legacy_are_parallel_not_substituted():
    row = decode_webcast_envelope(portal_payload())
    assert row['diamond_count'] == 600
    assert row['protocol_amount_coins'] == 600
    assert row['total_spend_coins'] == 600
    assert row['people_count'] == 400
    assert row['legacy_portal_total_coins'] == 1000
    assert row['legacy_portal_semantics'] == 'v2.21-v3.10_compat'


def test_normal_treasure_does_not_add_people_count():
    row = decode_webcast_envelope(synthetic_envelope_payload(
        envelope_id='E20', business_type=1, diamond_count=20, people_count=16, display=1
    ))
    assert row['diamond_count'] == 20
    assert row['total_spend_coins'] == 20
    assert row.get('legacy_portal_total_coins') is None


def test_piratetok_and_tikfinity_carry_same_parallel_facts():
    sample = {
        'display': 1,
        'envelopeInfo': {
            'envelopeId': 'E1000', 'businessType': 4,
            'diamondCount': 600, 'peopleCount': 400,
        },
    }
    p = normalize_envelope_event('envelope', sample, '@selftest')
    pe = p['structured']['envelope']
    assert pe['diamond_count'] == 600
    assert pe['legacy_portal_total_coins'] == 1000

    t = normalize_treasure('envelope', sample, '@selftest')
    te = t['structured']['envelope']
    assert te['diamond_count'] == 600
    assert te['legacy_portal_total_coins'] == 1000


def test_replay_consumes_node_raw_corpus_and_recovers_parallel_values():
    with tempfile.TemporaryDirectory() as td:
        session = Path(td)
        aux = session / '_aux_node_connector_auth_data'
        aux.mkdir(parents=True)
        payload = portal_payload()
        row = {
            'captured_at': '2026-10-04T00:00:00+09:00',
            'source': 'node_connector_auth',
            'transport': 'rawData',
            'message_type': 'WebcastEnvelopeMessage',
            'payload_size_bytes': len(payload),
            'payload_sha256': 'x',
            'payload_b64': base64.b64encode(payload).decode(),
        }
        (aux / 'events_node_wire.jsonl').write_text(json.dumps(row) + '\n', encoding='utf-8')
        report = analyze(session)
        assert report['verdict'] == 'positive_amount_observed'
        env = report['treasure']['envelopes'][0]
        assert env['diamond_count'] == 600
        assert env['legacy_portal_total_coins'] == 1000
        assert len(report['legacy_portal_1000_envelopes']) == 1


def main():
    test_protocol_and_legacy_are_parallel_not_substituted()
    test_normal_treasure_does_not_add_people_count()
    test_piratetok_and_tikfinity_carry_same_parallel_facts()
    test_replay_consumes_node_raw_corpus_and_recovers_parallel_values()
    print(json.dumps({'ok': True, 'tests': 4, 'protocol': 600, 'legacy_portal': 1000}))


if __name__ == '__main__':
    main()
