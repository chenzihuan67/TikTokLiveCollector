from __future__ import annotations

"""Post-session multi-source evidence compaction.

The live capture path stays simple and independently durable for every source.  Once
all workers are stopped, exact duplicate wire payloads are moved into one shared
content-addressed payload stream and source observations become lightweight metadata
rows.  Nothing is removed until the shared archive is fully written and verified.

This preserves forensic reconstruction while avoiding N near-identical copies as more
sources are added.
"""

import base64
import gzip
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Iterable

FORMAT = 2




POST_SESSION_DROP_NAMES = {
    "wire_messages.jsonl.gz",
    "websocket_messages_preparse.jsonl.gz",
    "events_raw.jsonl",
    "events_raw.jsonl.gz",
    "events_direct_raw.jsonl",
    "events_direct_raw.jsonl.gz",
    "events_node_raw.jsonl",
    "events_node_raw.jsonl.gz",
    "events_browser_dom_raw.jsonl",
    "events_browser_dom_raw.jsonl.gz",
    "events_tikfinity_raw.jsonl",
    "events_tikfinity_raw.jsonl.gz",
}

POST_SESSION_TARGETED_PLAIN_NAMES = {
    "direct_treasure_forensics.jsonl",
}


def _post_session_trim(master: Path, source_dirs: dict[str, Path]) -> dict:
    """Drop full-fidelity capture after a LIVE has been finalized.

    During LIVE we deliberately keep the widest possible evidence so a late parser or
    alternate source can still recover a treasure amount.  Once the room/session is
    terminal, that opportunity is over.  Persist analytical CLEAN/canonical/SQLite
    outputs plus the already-targeted treasure watcher/forensics, and remove the large
    generic network/raw streams.

    This is intentionally post-session only.  Failure to delete a file is reported but
    never damages the completed analytical session.
    """
    master = Path(master).resolve()
    evidence = master / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)

    compressed_targeted: list[dict] = []
    compressed_clean: list[dict] = []
    # Every source CLEAN stream is useful historical/analytical data.  Ensure any
    # sidecar that stopped before its own finalizer still ends as gzip, never plain.
    for path in list(master.rglob("events_clean.jsonl")):
        if not path.is_file():
            continue
        try:
            result = _gzip_plain_file(path)
            if result:
                result["path"] = _rel(Path(result["path"]), master)
                result["gzip"] = _rel(Path(result["gzip"]), master)
                compressed_clean.append(result)
        except Exception as exc:
            compressed_clean.append({"path": _rel(path, master), "error": f"{type(exc).__name__}: {exc}"})

    # Keep the PirateTok treasure-only forensic file, but gzip it after the worker has
    # stopped.  treasure_wire_watch is already gzip and therefore needs no rewrite.
    for path in list(master.rglob("*")):
        if not path.is_file() or path.name not in POST_SESSION_TARGETED_PLAIN_NAMES:
            continue
        try:
            result = _gzip_plain_file(path)
            if result:
                result["path"] = _rel(Path(result["path"]), master)
                result["gzip"] = _rel(Path(result["gzip"]), master)
                compressed_targeted.append(result)
        except Exception as exc:
            compressed_targeted.append({"path": _rel(path, master), "error": f"{type(exc).__name__}: {exc}"})

    discarded: list[dict] = []
    failed: list[dict] = []
    # rglob is used instead of only registered source roots so a sidecar that failed
    # before source registration cannot leave a giant orphan raw file behind.
    for path in list(master.rglob("*")):
        if not path.is_file() or path.name not in POST_SESSION_DROP_NAMES:
            continue
        # Never delete a retention report or targeted evidence under evidence/.
        try:
            path.relative_to(evidence)
            continue
        except Exception:
            pass
        try:
            size = path.stat().st_size
            rel = _rel(path, master)
            path.unlink()
            discarded.append({"path": rel, "bytes": size})
            marker = path.with_name(path.name + ".discarded.json")
            marker.write_text(json.dumps({
                "format": FORMAT,
                "policy": "post-session-trim",
                "original_name": path.name,
                "discarded_bytes": size,
                "reason": "full raw capture is useful only while LIVE is active; targeted treasure and analytical outputs retained",
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            failed.append({"path": _rel(path, master), "error": f"{type(exc).__name__}: {exc}"})

    discarded_bytes = sum(int(x.get("bytes") or 0) for x in discarded)
    report = {
        "format": FORMAT,
        "algorithm": "post-session-trim-v1",
        "retain_full_raw": False,
        "policy": "capture-wide-while-live_then-trim-on-finalize",
        "retained": [
            "session.db", "events_canonical.jsonl.gz", "events_clean.jsonl.gz",
            "treasure_wire_watch.jsonl.gz", "direct_treasure_forensics.jsonl.gz",
            "protocol_watch.jsonl.gz", "human exports and status/summary metadata",
        ],
        "discarded_files": discarded,
        "discarded_bytes": discarded_bytes,
        "discard_failures": failed,
        "clean_files_compressed": compressed_clean,
        "targeted_files_compressed": compressed_targeted,
        "saved_bytes": discarded_bytes + sum(int(x.get("saved_bytes") or 0) for x in compressed_targeted + compressed_clean),
        "input_bytes": discarded_bytes + sum(int(x.get("input_bytes") or 0) for x in compressed_targeted + compressed_clean),
        "output_bytes": sum(int(x.get("output_bytes") or 0) for x in compressed_targeted + compressed_clean),
    }
    report["saved_ratio"] = (report["saved_bytes"] / report["input_bytes"]) if report["input_bytes"] else 0.0
    (evidence / "retention_manifest.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def _json_line(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _open_det_gzip(path: Path):
    raw = path.open("wb")
    gz = gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=0)
    return raw, gz


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _rel(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except Exception:
        return str(path)


def _discover(source_dirs: dict[str, Path], name: str) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for source, root in source_dirs.items():
        root = Path(root)
        p = root / name
        if p.is_file():
            key = str(p.resolve())
            if key not in seen:
                seen.add(key)
                out.append((source, p))
    return out


def _compact_wire(master: Path, source_dirs: dict[str, Path], tmp: Path) -> dict:
    inputs = _discover(source_dirs, "wire_messages.jsonl.gz")
    if len(inputs) < 2:
        return {"enabled": False, "reason": "fewer_than_two_wire_sources", "inputs": len(inputs)}

    payload_path = tmp / "wire_payloads.jsonl.gz"
    obs_path = tmp / "wire_observations.jsonl.gz"
    p_raw, p_gz = _open_det_gzip(payload_path)
    o_raw, o_gz = _open_det_gzip(obs_path)
    seen: set[str] = set()
    observations = 0
    invalid = 0
    input_bytes = sum(p.stat().st_size for _, p in inputs)
    try:
        for source, path in inputs:
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                for line_no, line in enumerate(fh, 1):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError("wire row is not an object")
                        b64 = row.pop("payload_b64")
                        sha = str(row.get("payload_sha256") or "")
                        if not sha:
                            raise ValueError("missing payload_sha256")
                        row["source"] = str(row.get("source") or source)
                        row["payload_store_format"] = "tlc-shared-wire-v1"
                        o_gz.write(_json_line(row))
                        observations += 1
                        if sha not in seen:
                            payload = base64.b64decode(b64, validate=False)
                            actual = hashlib.sha256(payload).hexdigest()
                            if actual != sha:
                                raise ValueError(f"payload hash mismatch {actual} != {sha}")
                            p_gz.write(_json_line({
                                "payload_sha256": sha,
                                "payload_size_bytes": len(payload),
                                "payload_b64": b64,
                            }))
                            seen.add(sha)
                    except Exception as exc:
                        invalid += 1
                        raise RuntimeError(f"wire compaction failed at {path}:{line_no}: {exc}") from exc
    finally:
        p_gz.close(); p_raw.close(); o_gz.close(); o_raw.close()

    output_bytes = payload_path.stat().st_size + obs_path.stat().st_size
    return {
        "enabled": True,
        "inputs": [{"source": s, "path": _rel(p, master), "bytes": p.stat().st_size} for s, p in inputs],
        "input_bytes": input_bytes,
        "output_bytes": output_bytes,
        "saved_bytes": max(0, input_bytes - output_bytes),
        "observations": observations,
        "unique_payloads": len(seen),
        "dedupe_ratio": (len(seen) / observations) if observations else 1.0,
        "invalid": invalid,
        "payload_file": "wire_payloads.jsonl.gz",
        "observations_file": "wire_observations.jsonl.gz",
        "payload_sha256": _sha256_file(payload_path),
        "observations_sha256": _sha256_file(obs_path),
        "source_files": [str(p) for _, p in inputs],
    }


def _compact_preparse(master: Path, source_dirs: dict[str, Path], tmp: Path) -> dict:
    inputs = _discover(source_dirs, "websocket_messages_preparse.jsonl.gz")
    if len(inputs) < 2:
        return {"enabled": False, "reason": "fewer_than_two_preparse_sources", "inputs": len(inputs)}
    out_path = tmp / "websocket_preparse_multisource.jsonl.gz"
    raw, gz = _open_det_gzip(out_path)
    observations = 0
    input_bytes = sum(p.stat().st_size for _, p in inputs)
    try:
        for source, path in inputs:
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                for line_no, line in enumerate(fh, 1):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError("preparse row is not an object")
                        # Verify exact payload evidence before removing source copies.
                        b64 = row.get("payload_b64")
                        sha = str(row.get("payload_sha256") or "")
                        if b64 is None or not sha:
                            raise ValueError("missing payload evidence")
                        payload = base64.b64decode(b64, validate=False)
                        if hashlib.sha256(payload).hexdigest() != sha:
                            raise ValueError("payload hash mismatch")
                        row["source"] = str(row.get("source") or source)
                        gz.write(_json_line(row))
                        observations += 1
                    except Exception as exc:
                        raise RuntimeError(f"preparse compaction failed at {path}:{line_no}: {exc}") from exc
    finally:
        gz.close(); raw.close()
    output_bytes = out_path.stat().st_size
    return {
        "enabled": True,
        "inputs": [{"source": s, "path": _rel(p, master), "bytes": p.stat().st_size} for s, p in inputs],
        "input_bytes": input_bytes,
        "output_bytes": output_bytes,
        "saved_bytes": max(0, input_bytes - output_bytes),
        "observations": observations,
        "file": "websocket_preparse_multisource.jsonl.gz",
        "sha256": _sha256_file(out_path),
        "source_files": [str(p) for _, p in inputs],
    }


def _gzip_plain_file(path: Path) -> dict | None:
    if not path.is_file() or path.stat().st_size == 0:
        return None
    out = Path(str(path) + ".gz")
    tmp = Path(str(out) + ".tmp")
    raw, gz = _open_det_gzip(tmp)
    try:
        with path.open("rb") as src:
            shutil.copyfileobj(src, gz, length=1024 * 1024)
    finally:
        gz.close(); raw.close()
    # Verify gzip can be fully read before replacing anything.
    with gzip.open(tmp, "rb") as test:
        while test.read(1024 * 1024):
            pass
    os.replace(tmp, out)
    before = path.stat().st_size
    after = out.stat().st_size
    path.unlink()
    return {"path": str(path), "gzip": str(out), "input_bytes": before, "output_bytes": after, "saved_bytes": max(0, before-after), "sha256": _sha256_file(out)}

def _compact_aux_payloads(master: Path, source_dirs: dict[str, Path], tmp: Path) -> dict:
    """Exact SHA-256 dedupe for supplemental JSONL observations."""
    names = ("events_node_raw.jsonl", "events_browser_dom_raw.jsonl", "events_tikfinity_raw.jsonl")
    inputs=[]
    for source, sd in source_dirs.items():
        for name in names:
            p=Path(sd)/name
            if p.is_file(): inputs.append((source,p))
    if not inputs: return {"enabled":False,"reason":"no_aux_payloads","inputs":0}
    payload_path=tmp/'aux_payloads.jsonl.gz'; obs_path=tmp/'aux_observations.jsonl.gz'
    pr,pg=_open_det_gzip(payload_path); oraw,og=_open_det_gzip(obs_path); seen=set(); observations=0
    try:
        for source,p in inputs:
            with p.open('r',encoding='utf-8') as fh:
                for line_no,line in enumerate(fh,1):
                    if not line.strip(): continue
                    row=json.loads(line); data=row.get('data',row.get('snapshot',row))
                    canonical=json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf-8')
                    sha=hashlib.sha256(canonical).hexdigest()
                    og.write(_json_line({'source':source,'source_file':_rel(p,master),'line':line_no,'payload_sha256':sha,'observed_at':row.get('captured_at') or row.get('observed_at')}))
                    if sha not in seen: pg.write(_json_line({'payload_sha256':sha,'payload_size_bytes':len(canonical),'payload':data})); seen.add(sha)
                    observations+=1
    finally: pg.close();pr.close();og.close();oraw.close()
    return {'enabled':True,'inputs':[{'source':s,'path':_rel(p,master),'bytes':p.stat().st_size} for s,p in inputs],'observations':observations,'unique_payloads':len(seen),'input_bytes':sum(p.stat().st_size for _,p in inputs),'output_bytes':payload_path.stat().st_size+obs_path.stat().st_size,'payload_file':'aux_payloads.jsonl.gz','observations_file':'aux_observations.jsonl.gz','payload_sha256':_sha256_file(payload_path),'observations_sha256':_sha256_file(obs_path),'source_files':[str(p) for _,p in inputs]}


def compact_session_evidence(master: Path, source_dirs: dict[str, Path], *, retain_full_raw: bool = True) -> dict:
    """Compact completed multi-source evidence and return a durable report.

    This function is intentionally post-session. Live capture never waits for dedupe
    or shared-storage bookkeeping. If compaction fails, source originals are untouched.
    """
    master = Path(master).resolve()
    # Never mutate replay/import inputs outside the output session tree. Live sources
    # are the master session itself or worker subdirectories; replay sources are
    # external historical folders and must remain read-only.
    safe_sources: dict[str, Path] = {}
    for source, raw in source_dirs.items():
        rp = Path(raw).resolve()
        try:
            rp.relative_to(master)
        except Exception:
            continue
        safe_sources[source] = rp
    source_dirs = safe_sources
    if not retain_full_raw:
        return _post_session_trim(master, source_dirs)
    evidence = master / "evidence"
    tmp = master / ".evidence_compact_tmp"
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    report: dict = {"format": FORMAT, "algorithm": "content-addressed-multisource-v1", "source_dirs": {k: _rel(Path(v), master) for k, v in source_dirs.items()}}
    try:
        wire = _compact_wire(master, source_dirs, tmp)
        pre = _compact_preparse(master, source_dirs, tmp)
        aux = _compact_aux_payloads(master, source_dirs, tmp)
        report["wire"] = wire
        report["preparse"] = pre
        report["aux_payloads"] = aux
        # Commit archive files first. Source copies are not removed before this point.
        evidence.mkdir(parents=True, exist_ok=True)
        for p in tmp.iterdir():
            os.replace(p, evidence / p.name)
        shutil.rmtree(tmp, ignore_errors=True)

        removed: list[dict] = []
        for section in (wire, pre, aux):
            if not section.get("enabled"):
                continue
            for raw_path in section.get("source_files") or []:
                p = Path(raw_path)
                if p.is_file():
                    size = p.stat().st_size
                    p.unlink()
                    marker = p.with_name(p.name + ".compacted.json")
                    marker.write_text(json.dumps({
                        "format": FORMAT,
                        "moved_to": _rel(evidence, p.parent),
                        "original_name": p.name,
                        "source": next((s for s, sd in source_dirs.items() if Path(sd).resolve() == p.parent.resolve()), ""),
                    }, ensure_ascii=False, indent=2), encoding="utf-8")
                    removed.append({"path": _rel(p, master), "bytes": size})

        # PirateTok emits a verbose decoded-event JSONL by design. It is valuable but
        # does not need to stay plain after the worker has stopped.
        plain_compressed = []
        for source, sd in source_dirs.items():
            sd = Path(sd)
            names = ["events_clean.jsonl"]
            # Supplemental observers intentionally keep verbose decoded evidence while
            # LIVE is running.  Once stopped, gzip every known plain raw stream so adding
            # more local implementations does not multiply final disk usage linearly.
            names.extend([
                "events_direct_raw.jsonl",
                "events_node_raw.jsonl",
                "events_browser_dom_raw.jsonl",
                "events_tikfinity_raw.jsonl",
            ])
            for name in dict.fromkeys(names):
                result = _gzip_plain_file(sd / name)
                if result:
                    result["source"] = source
                    plain_compressed.append(result)
        report["plain_files_compressed"] = plain_compressed
        report["removed_source_files"] = removed
        before = sum(int(x.get("input_bytes") or 0) for x in (wire, pre) if isinstance(x, dict)) + sum(int(x.get("input_bytes") or 0) for x in plain_compressed)
        after = sum(int(x.get("output_bytes") or 0) for x in (wire, pre) if isinstance(x, dict)) + sum(int(x.get("output_bytes") or 0) for x in plain_compressed)
        report["input_bytes"] = before
        report["output_bytes"] = after
        report["saved_bytes"] = max(0, before-after)
        report["saved_ratio"] = (report["saved_bytes"] / before) if before else 0.0
        report_path = evidence / "manifest.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
