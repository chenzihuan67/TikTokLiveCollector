"""PID-scoped last-good status; a failed read never invents a heartbeat."""
import json
import threading
from pathlib import Path
_cache = {}
_lock = threading.Lock()
def read_status(path, pid):
    key = (str(path), pid)
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8-sig'))
        if not isinstance(value, dict) or value.get('pid') != pid:
            raise ValueError('status belongs to another worker')
        with _lock:
            _cache[key] = dict(value)
        return value
    except (OSError, ValueError):
        with _lock:
            value = dict(_cache.get(key, {}))
        value['status_read_failed'] = True
        return value

_counts = {}
def session_counters(session, source, snapshot):
    """Keep observed maxima per process without adding repeated GUI polls."""
    pid = snapshot.get('pid')
    if pid is None: return snapshot
    with _lock:
        group = _counts.setdefault((str(session), source), {})
        counts = group.setdefault(pid, {})
        for field in ('event_count', 'envelope_count', 'amount_count'):
            value = int(snapshot.get(field) or 0)
            counts[field] = max(counts.get(field, 0), value)
            snapshot['worker_' + field] = value
            snapshot[field] = sum(c.get(field, 0) for c in group.values())
    return snapshot
