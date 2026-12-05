from __future__ import annotations

"""Create a bounded v3 diagnostic ZIP without authentication secrets.

This helper intentionally excludes auth/session credential storage and runtime browser
profiles. It packages session health/canonical metadata plus logs and schemas needed
for troubleshooting. Raw wire evidence is opt-in because it can be large and can
contain viewer-generated content.
"""

import argparse
import json
import zipfile
from pathlib import Path

from treasure_replay import analyze as analyze_treasure

SAFE_NAMES = {
    "collector.log", "event_counts.json", "schema.json", "session_ai.json",
    "v3_status.json", "v3_summary.json", "session.db", "shadow_anonymous.json",
}
SAFE_GLOBS = ("*.log",)
RAW_NAMES = {
    "events_raw.jsonl.gz", "events_direct_raw.jsonl.gz", "protocol_watch.jsonl.gz",
    "wire_messages.jsonl.gz", "websocket_messages_preparse.jsonl.gz", "treasure_wire_watch.jsonl.gz",
    "events_clean.jsonl.gz", "events_canonical.jsonl.gz",
    "wire_payloads.jsonl.gz", "wire_observations.jsonl.gz",
    "websocket_preparse_multisource.jsonl.gz", "manifest.json",
}


def is_safe(path: Path, root: Path, include_raw: bool) -> bool:
    rel = path.relative_to(root)
    if any(part.lower() in {"_runtime", "_runtime_state", "auth", "profile", "browser_profile"} for part in rel.parts):
        return False
    name = path.name
    if name in SAFE_NAMES:
        return True
    if include_raw and name in RAW_NAMES:
        return True
    # Worker/session logs are useful, but cap inclusion to files ending .log.
    if name.endswith(".log"):
        return True
    return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Create a secret-excluding TikTok LIVE Collector v3 diagnostic bundle.")
    ap.add_argument("session", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--include-raw", action="store_true", help="include raw/clean/wire evidence; may contain viewer content")
    args = ap.parse_args(argv)
    root = args.session.resolve()
    if not root.is_dir():
        raise SystemExit(f"session directory not found: {root}")
    out = args.out or root.parent / f"{root.name}_diagnostic.zip"
    files = [p for p in root.rglob("*") if p.is_file() and is_safe(p, root, args.include_raw)]
    manifest = {"format": 2, "session": root.name, "include_raw": bool(args.include_raw), "files": []}
    treasure_report = analyze_treasure(root)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(files):
            rel = p.relative_to(root).as_posix()
            # Prevent a pathological log/raw file from silently making a huge support bundle.
            size = p.stat().st_size
            if not args.include_raw and size > 32 * 1024 * 1024:
                continue
            zf.write(p, rel)
            manifest["files"].append({"path": rel, "size": size})
        treasure_text = json.dumps(treasure_report, ensure_ascii=False, indent=2) + "\n"
        zf.writestr("treasure_diagnosis.json", treasure_text)
        manifest["files"].append({"path": "treasure_diagnosis.json", "size": len(treasure_text.encode("utf-8")), "generated": True})
        zf.writestr("DIAGNOSTIC_MANIFEST.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
