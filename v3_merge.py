from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

MONEY_KINDS = {'gift', 'envelope', 'treasure_box', 'portal_result'}
SOURCE_ORDER = {'authenticated': 0, 'anonymous': 1, 'direct': 2, 'piratetok_js': 3, 'node_connector_auth': 4, 'node_connector': 5, 'browser_dom': 6, 'tikfinity': 7}



CRITICAL_FIELD_SUFFIXES = {
    'gift.quantity', 'gift.repeat_count', 'gift.diamond_count',
    'envelope.diamond_count', 'envelope.total_spend_coins', 'envelope.treasure_pool_coins',
    'envelope.promotion_coins', 'envelope.recipient_count', 'envelope.people_count',
    'treasure_box.diamond_count', 'treasure_box.total_spend_coins', 'treasure_box.treasure_pool_coins',
    'treasure_box.promotion_coins', 'treasure_box.recipient_count', 'treasure_box.people_count',
}

def _critical_path(path: str) -> bool:
    p = str(path or '')
    return any(p.endswith(suffix) for suffix in CRITICAL_FIELD_SUFFIXES)


def _stable_hash(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()[:32]


def _projection_digest(rec: dict) -> str:
    """Digest only user-visible/business truth, not source/provenance metadata."""
    obj = {
        'room_id': rec.get('room_id'), 'msg_id': rec.get('msg_id'),
        'create_time': rec.get('create_time'), 'raw_event_class': rec.get('raw_event_class'),
        'kind': rec.get('kind'), 'structured': _structured(rec),
    }
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8', 'replace')).hexdigest()


def _structured(rec: dict) -> dict:
    s = rec.get('structured')
    return s if isinstance(s, dict) else {}


def semantic_kind(rec: dict) -> str:
    s = _structured(rec)
    k = str(s.get('type') or rec.get('kind') or 'unknown')
    return k


def normalized_kind(rec: dict) -> str:
    k = semantic_kind(rec)
    if k in {'envelope', 'treasure_box', 'portal_result'}:
        return 'treasure_box'
    return k


def _env(rec: dict) -> dict:
    s = _structured(rec)
    for k in ('envelope', 'treasure_box'):
        if isinstance(s.get(k), dict):
            return s[k]
    return {}


def source_event_id(source: str, rec: dict) -> str:
    room = str(rec.get('room_id') or '')
    msg = str(rec.get('msg_id') or '')
    kind = normalized_kind(rec)
    if msg:
        return _stable_hash(f'{source}|{room}|{kind}|{msg}')
    # The full record is deterministic enough for source-local idempotency; source
    # is deliberately included so two observations never collapse before correlation.
    raw = json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return _stable_hash(f'{source}|{kind}|{raw}')


def correlation_key(source: str, rec: dict) -> tuple[str, bool]:
    """Return (key, strong).

    Money events are never fuzzy-matched.  TikTok msg_id is the primary identity.
    A treasure entity can use envelope_id, but lifecycle remains part of the event key.
    """
    room = str(rec.get('room_id') or '')
    kind = normalized_kind(rec)
    msg = str(rec.get('msg_id') or '')
    if msg:
        # Within one room TikTok msg_id is the strongest cross-source identity we have.
        return f'msg|{room}|{kind}|{msg}', True

    if kind == 'treasure_box':
        env = _env(rec)
        eid = str(env.get('envelope_id') or '')
        lifecycle = str(env.get('lifecycle') or _structured(rec).get('event_subtype') or 'unknown')
        if eid:
            return f'env|{room}|{eid}|{lifecycle}', True
        return f'isolated|{source}|{source_event_id(source, rec)}', False

    if kind == 'gift':
        gift = _structured(rec).get('gift') if isinstance(_structured(rec).get('gift'), dict) else {}
        # order/log IDs are event-level. group_id normally identifies a streak/entity,
        # so include the streak position to avoid collapsing separate updates.
        for field_name in ('order_id', 'log_id'):
            val = gift.get(field_name)
            if val not in (None, '', 0, '0'):
                return f'giftbiz|{room}|{field_name}|{val}', True
        group_id = gift.get('group_id')
        if group_id not in (None, '', 0, '0'):
            gid = gift.get('gift_id') or gift.get('id') or ''
            repeat = gift.get('repeat_count') if gift.get('repeat_count') is not None else gift.get('quantity')
            repeat_end = gift.get('repeat_end')
            return f'giftgroup|{room}|{group_id}|{gid}|{repeat}|{repeat_end}', True
        return f'isolated|{source}|{source_event_id(source, rec)}', False

    # Conservative exact semantic fallback for non-money human actions only.
    if kind in {'comment', 'emote_chat', 'join', 'follow', 'share'}:
        s = _structured(rec)
        u = s.get('user') if isinstance(s.get('user'), dict) else {}
        uid = str(u.get('user_id') or u.get('unique_id') or u.get('display_id') or '')
        ct = str(rec.get('create_time') or '')
        content = str(s.get('message') or s.get('original_message') or '') if kind in {'comment', 'emote_chat'} else kind
        if uid and ct and content:
            return 'semantic|' + _stable_hash(f'{room}|{kind}|{uid}|{ct}|{content}'), True

    return f'isolated|{source}|{source_event_id(source, rec)}', False


def _emptyish(v: Any) -> bool:
    return v is None or v == '' or v == [] or v == {}


def _positive_int(v: Any) -> int | None:
    try:
        n = int(v)
    except Exception:
        return None
    return n if n > 0 else None


def _legacy_portal_candidate(env: dict) -> tuple[int | None, str | None, dict]:
    if not isinstance(env, dict):
        return None, None, {}
    try:
        biz = int(env.get('business_type')) if env.get('business_type') not in (None, '') else None
    except Exception:
        biz = None
    if biz != 4:
        return None, None, {}
    existing = _positive_int(env.get('legacy_portal_total_coins'))
    pool = _positive_int(env.get('diamond_count')) or _positive_int(env.get('treasure_pool_coins'))
    people = _positive_int(env.get('people_count')) or _positive_int(env.get('recipient_count'))
    if existing is not None:
        return existing, str(env.get('legacy_portal_semantics') or 'v2.21-v3.10_compat'), {
            'pool': _positive_int(env.get('legacy_portal_pool_component')) or pool,
            'aux': _positive_int(env.get('legacy_portal_aux_component')) or people,
            'aux_source': str(env.get('legacy_portal_aux_source') or 'field6_people_count'),
        }
    if pool is not None and people is not None:
        return int(pool + people), 'v2.21-v3.10_compat', {
            'pool': pool, 'aux': people, 'aux_source': 'field6_people_count',
        }
    return None, None, {}


def _enrich_treasure_legacy_compat(merged: dict, records: list[tuple[str, str, dict]], provenance: dict) -> None:
    """Carry the historical Portal total without redefining protocol money fields.

    v2.21-v3.10 displayed business_type=4 as field5 + field6. v3.17.1
    retains that old result under explicit compatibility keys, requires the exact
    treasure entity/event merge, and never lets cleanup/default zeros erase it.
    """
    if normalized_kind(merged) != 'treasure_box':
        return
    observations = []
    for source, _sid, rec in records:
        env = _env(rec)
        total, semantics, components = _legacy_portal_candidate(env)
        if total is None:
            continue
        observations.append({
            'source': str(source), 'total': int(total), 'semantics': semantics,
            'pool': components.get('pool'), 'aux': components.get('aux'),
            'aux_source': components.get('aux_source'),
        })
    if not observations:
        return
    values = sorted({x['total'] for x in observations})
    structured = _structured(merged)
    for key in ('envelope', 'treasure_box'):
        env = structured.get(key)
        if not isinstance(env, dict):
            continue
        if len(values) == 1:
            chosen = observations[0]
            env['legacy_portal_total_coins'] = int(values[0])
            env['legacy_portal_total_derived'] = True
            env['legacy_portal_semantics'] = chosen.get('semantics') or 'v2.21-v3.10_compat'
            env['legacy_portal_confidence'] = 'compatibility_not_protocol_money_proof'
            if chosen.get('pool') is not None:
                env['legacy_portal_pool_component'] = int(chosen['pool'])
            if chosen.get('aux') is not None:
                env['legacy_portal_aux_component'] = int(chosen['aux'])
            env['legacy_portal_aux_source'] = chosen.get('aux_source') or 'field6_people_count'
            env['legacy_portal_sources'] = sorted({x['source'] for x in observations})
            env.pop('legacy_portal_conflict_values', None)
        else:
            env['legacy_portal_conflict_values'] = values
            env['legacy_portal_sources'] = sorted({x['source'] for x in observations})
    provenance['structured.envelope.legacy_portal_total_coins'] = sorted({x['source'] for x in observations})
    provenance['structured.treasure_box.legacy_portal_total_coins'] = sorted({x['source'] for x in observations})


def _enrich_treasure_amount(merged: dict, records: list[tuple[str, str, dict]], conflicts: list[dict], provenance: dict, preferred_source: str) -> None:
    """Resolve treasure amount from any positive multi-source observation.

    Proto3 default zero is not evidence of a zero-coin treasure.  Supplemental
    observers are specifically useful when AUTH/ANON only receive cleanup shells,
    so a positive amount from any source must enrich the entity/event rather than
    lose to a preferred source's synthetic/default zero.  Conflicting positive
    amounts remain a critical integrity conflict and are never silently hidden.
    """
    if normalized_kind(merged) != 'treasure_box':
        return
    candidates: list[dict] = []
    for source, _sid, rec in records:
        env = _env(rec)
        amount = _positive_int(env.get('diamond_count'))
        field = 'diamond_count'
        if amount is None:
            amount = _positive_int(env.get('treasure_pool_coins'))
            field = 'treasure_pool_coins'
        if amount is None:
            continue
        declared = str(env.get('amount_source') or '').strip()
        candidates.append({
            'source': source, 'amount_source': declared or source, 'amount': amount,
            'field': field, 'envelope_id': str(env.get('envelope_id') or ''),
        })
    if not candidates:
        return
    candidates.sort(key=lambda c: (0 if c['source'] == preferred_source else 1, SOURCE_ORDER.get(c['source'], 99), c['source'], c['amount']))
    chosen = candidates[0]
    unique = sorted({int(c['amount']) for c in candidates})
    structured = _structured(merged)
    for key in ('envelope', 'treasure_box'):
        env = structured.get(key)
        if not isinstance(env, dict):
            continue
        env['diamond_count'] = int(chosen['amount'])
        if _positive_int(env.get('treasure_pool_coins')) is None:
            env['treasure_pool_coins'] = int(chosen['amount'])
        env['amount_source'] = str(chosen['amount_source'])
        env['amount_candidates'] = copy.deepcopy(candidates)
        presence = env.get('field_presence')
        if not isinstance(presence, dict):
            presence = {}
            env['field_presence'] = presence
        presence['diamond_count'] = True
    provenance['structured.envelope.diamond_count'] = sorted({str(c['source']) for c in candidates})
    provenance['structured.treasure_box.diamond_count'] = sorted({str(c['source']) for c in candidates})
    # A preferred source's implicit/default 0 is not a conflicting monetary fact when
    # another route has explicit positive evidence. Remove only those synthetic-default
    # conflicts; real positive-vs-positive disagreement remains critical below.
    if len(unique) == 1:
        amount_suffixes = ('.diamond_count', '.treasure_pool_coins')
        conflicts[:] = [c for c in conflicts if not (
            isinstance(c, dict)
            and str(c.get('path') or '').endswith(amount_suffixes)
            and c.get('resolution') == 'keep_preferred_unresolved_presence'
            and (c.get('left') in (0, False, '0') or c.get('right') in (0, False, '0'))
        )]
    if len(unique) > 1:
        marker = {
            'path': 'structured.envelope.diamond_count',
            'left': unique[0], 'right': unique[1:],
            'sources': sorted({str(c['source']) for c in candidates}),
            'resolution': f"selected_{chosen['source']}_by_source_priority",
            'severity': 'critical', 'kind': 'treasure_amount_conflict',
            'candidates': copy.deepcopy(candidates),
        }
        if not any(x.get('kind') == 'treasure_amount_conflict' and x.get('candidates') == marker['candidates'] for x in conflicts if isinstance(x, dict)):
            conflicts.append(marker)


def _merge_value(a: Any, b: Any, path: str, conflicts: list[dict], provenance: dict, source_a: str, source_b: str):
    if _emptyish(a) and not _emptyish(b):
        provenance[path] = sorted(set(provenance.get(path, [source_a]) + [source_b]))
        return copy.deepcopy(b)
    if _emptyish(b):
        return a
    if isinstance(a, dict) and isinstance(b, dict):
        out = copy.deepcopy(a)
        for k, v in b.items():
            p = f'{path}.{k}' if path else k
            if k not in out:
                out[k] = copy.deepcopy(v)
                provenance[p] = [source_b]
            else:
                out[k] = _merge_value(out[k], v, p, conflicts, provenance, source_a, source_b)
        return out
    if isinstance(a, list) and isinstance(b, list):
        if a == b:
            provenance[path] = sorted(set(provenance.get(path, [source_a]) + [source_b]))
            return a
        conflicts.append({'path': path, 'left': a, 'right': b, 'sources': [source_a, source_b], 'resolution': 'keep_preferred', 'severity': 'critical' if _critical_path(path) else 'diagnostic'})
        return a
    if a == b:
        provenance[path] = sorted(set(provenance.get(path, [source_a]) + [source_b]))
        return a
    # Proto3 implicit-presence warning: a parsed default value may mean absent on wire.
    # Do not silently erase the discrepancy; prefer concrete non-default evidence while
    # recording the conflict for diagnostics/replay.
    if a in (0, False) and b not in (0, False, None, ''):
        if _critical_path(path):
            conflicts.append({'path': path, 'left': a, 'right': b, 'sources': [source_a, source_b], 'resolution': 'keep_preferred_unresolved_presence', 'severity': 'critical'})
            return a
        conflicts.append({'path': path, 'left': a, 'right': b, 'sources': [source_a, source_b], 'resolution': 'prefer_nondefault', 'severity': 'diagnostic'})
        provenance[path] = [source_b]
        return copy.deepcopy(b)
    if b in (0, False) and a not in (0, False, None, ''):
        conflicts.append({'path': path, 'left': a, 'right': b, 'sources': [source_a, source_b], 'resolution': 'keep_preferred' if _critical_path(path) else 'prefer_nondefault', 'severity': 'critical' if _critical_path(path) else 'diagnostic'})
        provenance[path] = [source_a]
        return a
    conflicts.append({'path': path, 'left': a, 'right': b, 'sources': [source_a, source_b], 'resolution': 'keep_preferred', 'severity': 'critical' if _critical_path(path) else 'diagnostic'})
    return a


@dataclass
class PendingCanonical:
    canonical_id: str
    key: str
    strong: bool
    first_seen: float
    records: list[tuple[str, str, dict]] = field(default_factory=list)


class CanonicalMerger:
    def __init__(self, preferred_source: str = 'authenticated'):
        self.preferred_source = preferred_source
        self.pending: dict[str, PendingCanonical] = {}
        self.finalized: dict[str, tuple[str, dict, list[tuple[str, str]]]] = {}
        self.entities: dict[tuple[str, str, str], dict] = {}

    def add(self, source: str, rec: dict, now_ts: float):
        sid = source_event_id(source, rec)
        key, strong = correlation_key(source, rec)
        cid = _stable_hash('canonical|' + key)
        if key in self.finalized:
            old_cid, old_rec, refs = self.finalized[key]
            if not any(s == source and eid == sid for s, eid in refs):
                refs = refs + [(source, sid)]
                # Late evidence enriches the already-finalized canonical record.
                merged = self._merge_late(old_rec, source, sid, rec, key, strong, refs)
                projection_changed = _projection_digest(old_rec) != _projection_digest(merged)
                self.finalized[key] = (old_cid, merged, refs)
                return {'late_update': (old_cid, merged, refs), 'projection_changed': projection_changed, 'source_event_id': sid, 'key': key, 'strong': strong}
            return {'duplicate': True, 'source_event_id': sid, 'key': key, 'strong': strong}
        p = self.pending.get(key)
        if p is None:
            p = PendingCanonical(cid, key, strong, now_ts, [])
            self.pending[key] = p
        if not any(s == source and eid == sid for s, eid, _ in p.records):
            p.records.append((source, sid, copy.deepcopy(rec)))
        return {'pending': p, 'source_event_id': sid, 'key': key, 'strong': strong}


    def ready(self, now_ts: float, delay: float = 1.25, force: bool = False):
        out = []
        for key, p in list(self.pending.items()):
            if force or now_ts - p.first_seen >= delay:
                result = self._finalize(p)
                self.finalized[key] = (result[0], result[1], result[2])
                out.append(result)
                del self.pending[key]
        return out

    def _projection_eligible(self, key: str, strong: bool, records: list[tuple[str, str, dict]]) -> bool:
        kind = normalized_kind(records[0][2]) if records else 'unknown'
        if strong:
            return True
        if kind in MONEY_KINDS:
            # Weak money identity cannot safely dedupe across routes.  Only the selected
            # accounting source is projected; every observation remains in source_events.
            return any(source == self.preferred_source for source, _, _ in records)
        if kind in {'connect', 'disconnect', 'status'}:
            return any(source == self.preferred_source for source, _, _ in records)
        return True

    def _merge_records(self, records: list[tuple[str, str, dict]], cid: str, key: str, strong: bool):
        records = sorted(records, key=lambda x: (0 if x[0] == self.preferred_source else 1, SOURCE_ORDER.get(x[0], 99), x[0], x[1]))
        source0, eid0, base = records[0]
        merged = copy.deepcopy(base)
        sources, refs, conflicts, provenance = [], [], [], {}
        for source, eid, rec in records:
            sources.append(source)
            refs.append((source, eid))
            if source == source0 and eid == eid0:
                continue
            merged['structured'] = _merge_value(_structured(merged), _structured(rec), 'structured', conflicts, provenance, source0, source)
            for k in ('room_id', 'msg_id', 'create_time', 'raw_event_class'):
                if _emptyish(merged.get(k)) and not _emptyish(rec.get(k)):
                    merged[k] = rec.get(k)
        _enrich_treasure_amount(merged, records, conflicts, provenance, self.preferred_source)
        _enrich_treasure_legacy_compat(merged, records, provenance)
        merged['schema_version'] = '4.0'
        merged['collector_version'] = '3.17.1'
        merged['canonical_event_id'] = cid
        merged['sources'] = sorted(set(sources))
        merged['source_event_refs'] = [{'source': s, 'source_event_id': eid} for s, eid in refs]
        merged['merge'] = {
            'strategy': 'strong_id' if strong else 'source_isolated',
            'strong': bool(strong),
            'algorithm_version': '3.17.1',
            'correlation_key': key,
        }
        merged['field_provenance'] = provenance
        merged['conflicts'] = conflicts
        merged['projection_eligible'] = self._projection_eligible(key, strong, records)
        return cid, merged, refs

    def _finalize(self, p: PendingCanonical):
        return self._merge_records(p.records, p.canonical_id, p.key, p.strong)

    def _merge_late(self, old: dict, source: str, sid: str, rec: dict, key: str, strong: bool, refs: list[tuple[str, str]]):
        merged = copy.deepcopy(old)
        sources = sorted(set(list(merged.get('sources') or []) + [source]))
        conflicts = list(merged.get('conflicts') or [])
        provenance = dict(merged.get('field_provenance') or {})
        preferred = self.preferred_source
        # Existing canonical is already deterministic.  Late evidence only enriches fields;
        # it never rewrites a non-empty conflicting fact without recording the conflict.
        if source == preferred and preferred not in set(old.get('sources') or []):
            old_source = str((old.get('sources') or ['existing'])[0])
            # Preferred evidence arrived after initial projection. Canonical DB truth is
            # updated to prefer it; the live projection invariant will deliberately flag
            # if a money value changed after it was already emitted.
            merged['structured'] = _merge_value(_structured(rec), _structured(merged), 'structured', conflicts, provenance, source, old_source)
            for k in ('room_id', 'msg_id', 'create_time', 'raw_event_class'):
                if not _emptyish(rec.get(k)):
                    merged[k] = rec.get(k)
        else:
            merged['structured'] = _merge_value(_structured(merged), _structured(rec), 'structured', conflicts, provenance, preferred, source)
        old_amount_source = str(_env(old).get('amount_source') or '')
        old_source_for_amount = old_amount_source if old_amount_source in set(old.get('sources') or []) else str((old.get('sources') or ['existing'])[0])
        late_records = [(old_source_for_amount, 'existing', old), (source, sid, rec)]
        _enrich_treasure_amount(merged, late_records, conflicts, provenance, self.preferred_source)
        _enrich_treasure_legacy_compat(merged, late_records, provenance)
        merged['sources'] = sources
        merged['source_event_refs'] = [{'source': s, 'source_event_id': eid} for s, eid in refs]
        merged['field_provenance'] = provenance
        merged['conflicts'] = conflicts
        merged['merge'] = dict(merged.get('merge') or {}, late_update=True, strong=bool(strong), correlation_key=key)
        return merged

    def update_entity(self, canonical: dict):
        if normalized_kind(canonical) != 'treasure_box':
            return None
        env = _env(canonical)
        eid = str(env.get('envelope_id') or '')
        if not eid:
            return None
        room = str(canonical.get('room_id') or env.get('room_id') or '')
        # TikTok envelope_id is the stable treasure identity. Direct observers can omit
        # room_id, so including room_id in the in-memory key split one real box into two.
        key = ('treasure_box', eid, '')
        state = self.entities.get(key) or {
            'entity_type': 'treasure_box', 'entity_id': eid, 'room_id': room,
            'event_ids': [], 'observed_lifecycles': {}, 'sources': [],
            'amount_known': False, 'amount_coins': None, 'amount_sources': [],
            'legacy_portal_total_known': False, 'legacy_portal_total_coins': None,
            'legacy_portal_sources': [], 'legacy_portal_observations': {},
            'first_seen_at': canonical.get('captured_at'), 'last_seen_at': canonical.get('captured_at'),
        }
        state.setdefault('room_ids', [])
        if room and room not in state['room_ids']:
            state['room_ids'].append(room)
        state['room_ids'] = sorted(set(state['room_ids']))
        if room and not state.get('room_id'):
            state['room_id'] = room
        cid = str(canonical.get('canonical_event_id') or '')
        if cid and cid not in state['event_ids']:
            state['event_ids'].append(cid)
        life = str(env.get('lifecycle') or _structured(canonical).get('event_subtype') or 'unknown')
        state['observed_lifecycles'][life] = True
        state['sources'] = sorted(set(state.get('sources', []) + list(canonical.get('sources') or [])))
        # Treasure amount is an entity fact, not a lifecycle-local default.  Prefer
        # an explicitly observed positive diamond_count/pool value from any source;
        # never turn an absent proto3 scalar into a synthetic 0-coin treasure.
        amount = env.get('diamond_count')
        if amount in (None, '', 0, '0'):
            amount = env.get('treasure_pool_coins')
        try:
            amount_i = int(amount) if amount not in (None, '') else None
        except Exception:
            amount_i = None
        observations = state.setdefault('amount_observations', {})
        candidates = env.get('amount_candidates') or []
        if amount_i is not None and amount_i > 0:
            candidates = list(candidates) + [{'amount': amount_i, 'amount_source': env.get('amount_source') or canonical.get('source') or 'unknown'}]
        for candidate in candidates:
            value = _positive_int(candidate.get('amount'))
            if value:
                source = str(candidate.get('amount_source') or candidate.get('source') or 'unknown')
                observations.setdefault(str(value), [])
                observations[str(value)] = sorted(set(observations[str(value)] + [source]))
        state['amount_conflict'] = len(observations) > 1
        state['amount_known'] = len(observations) == 1
        state['amount_coins'] = int(next(iter(observations))) if len(observations) == 1 else None
        state['amount_sources'] = sorted({s for sources in observations.values() for s in sources})

        legacy_total, legacy_semantics, legacy_components = _legacy_portal_candidate(env)
        legacy_obs = state.setdefault('legacy_portal_observations', {})
        if legacy_total is not None:
            legacy_source_values = list(env.get('legacy_portal_sources') or [])
            if not legacy_source_values:
                legacy_source_values = list(canonical.get('sources') or []) or [canonical.get('source') or 'unknown']
            legacy_obs.setdefault(str(int(legacy_total)), [])
            legacy_obs[str(int(legacy_total))] = sorted(set(legacy_obs[str(int(legacy_total))] + [str(x) for x in legacy_source_values]))
            state['legacy_portal_semantics'] = legacy_semantics or 'v2.21-v3.10_compat'
            state['legacy_portal_components'] = {k: v for k, v in legacy_components.items() if v is not None}
        state['legacy_portal_total_conflict'] = len(legacy_obs) > 1
        state['legacy_portal_total_known'] = len(legacy_obs) == 1
        state['legacy_portal_total_coins'] = int(next(iter(legacy_obs))) if len(legacy_obs) == 1 else None
        state['legacy_portal_sources'] = sorted({src for srcs in legacy_obs.values() for src in srcs})

        state['last_seen_at'] = canonical.get('captured_at') or state.get('last_seen_at')
        ls = {k for k, v in state['observed_lifecycles'].items() if v}
        state['lifecycle_complete'] = bool((ls & {'sent', 'create', 'created', 'active'}) and (ls & {'result', 'cleanup', 'closed', 'finished'}))
        state['amount_complete'] = bool(state.get('amount_known'))
        state['source_gap'] = not state['lifecycle_complete'] or not state['amount_complete']
        self.entities[key] = state
        return key, state
