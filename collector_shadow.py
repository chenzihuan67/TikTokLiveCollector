from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from atomic_io import atomic_json_write
from pathlib import Path


def _atomic_json(path: Path, obj: dict) -> bool:
    ok = atomic_json_write(path, obj, retries=8, raise_on_failure=False)
    if not ok:
        print(json.dumps({'event':'manifest_write_failed','at':time.time(),
                          'error':'atomic_replace_failed'}, ensure_ascii=False), flush=True)
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--target', required=True)
    ap.add_argument('--data-root', required=True)
    ap.add_argument('--config-root', required=True)
    ap.add_argument('--stop-file', required=True)
    ap.add_argument('--manifest-file', required=True)
    ap.add_argument('--room-id', default='')
    args = ap.parse_args()

    data_root = Path(args.data_root).resolve()
    config_root = Path(args.config_root).resolve()
    stop_file = Path(args.stop_file).resolve()
    manifest_file = Path(args.manifest_file).resolve()
    data_root.mkdir(parents=True, exist_ok=True)
    config_root.mkdir(parents=True, exist_ok=True)

    # Hard isolation: shadow must never inherit monitor-account credentials.
    os.environ['TLC_FORCE_ANONYMOUS'] = '1'
    os.environ['TLC_SOURCE_MODE'] = 'anonymous'
    os.environ['TLC_DATA_ROOT'] = str(data_root)
    os.environ['TLC_CONFIG_ROOT'] = str(config_root)
    os.environ['TLC_SHADOW_MODE'] = '1'
    os.environ['TLC_SHADOW_QUIET'] = '1'
    # Japanese Windows commonly defaults redirected stdout to CP932.  The shadow
    # is evidence-only, so console rendering must never be able to crash capture.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
        except Exception:
            pass
    if str(args.room_id or '').strip():
        os.environ['TLC_ROOM_ID_OVERRIDE'] = str(args.room_id).strip()
    for key in ('TLC_TIKTOK_AUTH_ENABLED', 'TLC_TIKTOK_SESSIONID', 'TLC_TIKTOK_TARGET_IDC',
                'WHITELIST_AUTHENTICATED_SESSION_ID_HOST'):
        os.environ.pop(key, None)

    import collector

    async def run() -> None:
        c = collector.Collector(args.target)
        started_at = time.time()

        def manifest_payload(worker_state: str, **extra) -> dict:
            out = {
                'version': '3.17.1', 'role': 'anonymous_source', 'pid': os.getpid(),
                'target': args.target, 'session_dir': str(c.session_dir), 'state': worker_state,
                'started_at_unix': started_at,
            }
            try:
                cs = c.connection_snapshot() or {}
                tr = cs.get('transport') if isinstance(cs.get('transport'), dict) else {}
                out.update({
                    'connection_state': str(cs.get('state') or 'starting'),
                    'attempt': int(cs.get('attempt') or 0),
                    'disconnect_count': int(cs.get('disconnect_count') or 0),
                    'downtime_seconds': float(cs.get('downtime_seconds') or 0.0),
                    'last_connected_at': cs.get('last_connected_at'),
                    'last_disconnect_at': cs.get('last_disconnect_at'),
                    'last_reason': cs.get('last_reason'),
                    'host': tr.get('host'),
                    'profile': tr.get('profile'),
                })
            except Exception:
                out['connection_state'] = 'starting' if worker_state == 'running' else worker_state
            out['last_heartbeat_at_unix'] = time.time()
            out.update(extra)
            return out

        _atomic_json(manifest_file, manifest_payload('starting'))

        async def watcher() -> None:
            while not stop_file.exists():
                await asyncio.sleep(0.25)
            c.request_stop()
            try:
                if c.client is not None:
                    await c.client.disconnect()
            except Exception:
                pass

        async def heartbeat() -> None:
            while not stop_file.exists():
                _atomic_json(manifest_file, manifest_payload('running'))
                await asyncio.sleep(1.0)

        watch_task = asyncio.create_task(watcher())
        heartbeat_task = asyncio.create_task(heartbeat())
        state = 'running'
        try:
            _atomic_json(manifest_file, manifest_payload('running'))
            await c.run()
            state = 'ended' if getattr(c, 'end_reason', None) == 'live_ended' else 'stopped'
        except Exception as exc:
            state = 'error'
            _atomic_json(manifest_file, manifest_payload(state, error_class=type(exc).__name__, ended_at_unix=time.time()))
            raise
        finally:
            watch_task.cancel()
            heartbeat_task.cancel()
            await asyncio.gather(watch_task, heartbeat_task, return_exceptions=True)
            if state != 'error':
                _atomic_json(manifest_file, manifest_payload(state, last_reason=getattr(c, 'end_reason', None) or ('manual_stop' if stop_file.exists() else ''), ended_at_unix=time.time()))

    asyncio.run(run())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
