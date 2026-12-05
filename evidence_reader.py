from __future__ import annotations

"""Read/reconstruct v3.3 compacted multi-source wire evidence."""

import argparse
import gzip
import json
from pathlib import Path


def load_payloads(session: Path) -> dict[str, dict]:
    p = Path(session) / "evidence" / "wire_payloads.jsonl.gz"
    if not p.is_file():
        raise FileNotFoundError(p)
    out: dict[str, dict] = {}
    with gzip.open(p, "rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            sha = str(row.get("payload_sha256") or "")
            if sha:
                out[sha] = row
    return out


def iter_wire_records(session: Path, source: str | None = None):
    session = Path(session)
    payloads = load_payloads(session)
    obs = session / "evidence" / "wire_observations.jsonl.gz"
    if not obs.is_file():
        raise FileNotFoundError(obs)
    with gzip.open(obs, "rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            if source and str(row.get("source") or "") != source:
                continue
            sha = str(row.get("payload_sha256") or "")
            payload = payloads.get(sha)
            if payload is None:
                raise RuntimeError(f"missing shared payload {sha}")
            rec = dict(row)
            rec.pop("payload_store_format", None)
            rec["payload_b64"] = payload.get("payload_b64")
            yield rec


def _open_out(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "wt", encoding="utf-8", newline="\n")
    return path.open("w", encoding="utf-8", newline="\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Reconstruct source wire_messages from v3.3 shared evidence")
    ap.add_argument("session", type=Path)
    ap.add_argument("--source", choices=["authenticated", "anonymous", "direct"])
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with _open_out(args.out) as fh:
        for rec in iter_wire_records(args.session, args.source):
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            count += 1
    print(json.dumps({"ok": True, "source": args.source, "records": count, "out": str(args.out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
