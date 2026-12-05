"""Durable per-session connection lifecycle log for every collector source."""
from __future__ import annotations
import json, time, threading
from pathlib import Path
from datetime import datetime, timezone

_lock = threading.Lock()

def record(session_dir, source, state, *, reason="", error_class="", details=None):
    if not session_dir:
        return
    try:
        p = Path(session_dir) / "connection_events.jsonl"
        row = {
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "unix": time.time(), "source": str(source), "state": str(state),
            "reason": str(reason or ""), "error_class": str(error_class or ""),
            "details": details if isinstance(details, dict) else {},
        }
        p.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        with _lock, p.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line); fh.flush()
    except Exception:
        # Connection logging must never interfere with capture.
        pass
