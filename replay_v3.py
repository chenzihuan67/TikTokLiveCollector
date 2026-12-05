from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from v3_pipeline import V3Pipeline


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except Exception:
        return {}


def infer_state(session_dir: Path, source: str) -> dict:
    # Prefer the shadow heartbeat when replaying an anonymous worker; otherwise use
    # session_ai connection continuity.  Replay must preserve observed failures rather
    # than quietly declaring a completed source healthy.
    hb = session_dir.parent.parent.parent / 'shadow_anonymous.json' if source == 'anonymous' else None
    if hb and hb.exists():
        obj = load_json(hb)
        if obj:
            return obj
    ai = load_json(session_dir / 'session_ai.json')
    sess = ai.get('session') if isinstance(ai.get('session'), dict) else ai
    cc = sess.get('connection_continuity') if isinstance(sess, dict) and isinstance(sess.get('connection_continuity'), dict) else {}
    tr = cc.get('transport') if isinstance(cc.get('transport'), dict) else {}
    return {
        'connection_state': cc.get('state') or ('connected' if session_dir.exists() else 'unknown'),
        'state': cc.get('state') or 'stopped',
        'disconnect_count': cc.get('disconnect_count') or 0,
        'downtime_seconds': cc.get('downtime_seconds') or 0,
        'last_connected_at': cc.get('last_connected_at'),
        'last_disconnect_at': cc.get('last_disconnect_at'),
        'last_reason': cc.get('last_reason'),
        'host': tr.get('host'),
        'profile': tr.get('profile'),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='Replay stored Collector CLEAN streams into the v3 canonical database.')
    ap.add_argument('--authenticated', type=Path, help='authenticated/source session directory')
    ap.add_argument('--anonymous', type=Path, help='anonymous/source session directory')
    ap.add_argument('--out', type=Path, required=True, help='new replay output directory')
    ap.add_argument('--overwrite', action='store_true')
    args = ap.parse_args(argv)
    sources = []
    if args.authenticated:
        sources.append(('authenticated', args.authenticated))
    if args.anonymous:
        sources.append(('anonymous', args.anonymous))
    if not sources:
        ap.error('at least one source is required')
    if args.out.exists():
        if not args.overwrite:
            raise SystemExit(f'output already exists: {args.out}')
        shutil.rmtree(args.out)
    args.out.mkdir(parents=True, exist_ok=True)
    preferred = 'authenticated' if any(s == 'authenticated' for s, _ in sources) else sources[0][0]
    expected = [s for s, _ in sources]
    p = V3Pipeline(args.out, preferred_source=preferred, expected_sources=expected)
    try:
        final_states = {}
        for source, path in sources:
            if not path.exists():
                raise FileNotFoundError(path)
            p.register_source(source, path, role='replay', required=True)
            final_states[source] = infer_state(path, source)
            # Arm dual-source coverage at the common LIVE epoch. Final stopped/error
            # states are applied after deterministic replay so they do not erase
            # cross-source coverage evidence.
            p.report_source_state(source, {'connection_state':'connected','state':'connected','disconnect_count':0})
        # Offline replay is deterministic and should not depend on thread scheduling.
        p._drain_all(force=True)
        for source, state in final_states.items():
            p.report_source_state(source, state)
        p.stop(wait=False)
        summary = load_json(args.out / 'v3_summary.json')
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary.get('db_quick_check') == 'ok' else 2
    finally:
        try:
            p.store.close()
        except Exception:
            pass


if __name__ == '__main__':
    raise SystemExit(main())
