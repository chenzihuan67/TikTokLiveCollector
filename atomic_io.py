from __future__ import annotations

import json
import os
import random
import threading
import time
from pathlib import Path
from typing import Any


def _tmp_path(path: Path) -> Path:
    return path.with_name(
        f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.{random.randrange(1<<20):05x}"
    )


def atomic_text_write(
    path: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
    retries: int = 8,
    base_delay: float = 0.025,
    fsync: bool = True,
    raise_on_failure: bool = True,
) -> bool:
    """Write text via a per-write temp file and resilient replace.

    Windows antivirus/indexers and concurrent readers can transiently deny replace/rename.
    A diagnostic/status write must not reuse a shared ``.tmp`` filename because parallel
    heartbeats/event handlers can otherwise race each other.  Each call gets a unique temp
    path, fsyncs best-effort, retries sharing violations with bounded jitter, and always
    cleans up the temp file.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_path(path)
    last: BaseException | None = None
    try:
        with tmp.open("w", encoding=encoding, newline="\n") as f:
            f.write(text)
            f.flush()
            if fsync:
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
        for attempt in range(max(1, int(retries))):
            try:
                os.replace(tmp, path)
                return True
            except (PermissionError, OSError) as exc:
                last = exc
                if attempt + 1 >= max(1, int(retries)):
                    break
                time.sleep(base_delay * (attempt + 1) + random.random() * base_delay)
        if raise_on_failure:
            raise last or OSError(f"atomic replace failed: {path}")
        return False
    except Exception:
        if raise_on_failure:
            raise
        return False
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def atomic_json_write(
    path: Path | str,
    obj: Any,
    *,
    indent: int | None = 2,
    retries: int = 8,
    base_delay: float = 0.025,
    raise_on_failure: bool = True,
) -> bool:
    text = json.dumps(obj, ensure_ascii=False, indent=indent)
    if indent is not None:
        text += "\n"
    return atomic_text_write(
        path,
        text,
        retries=retries,
        base_delay=base_delay,
        raise_on_failure=raise_on_failure,
    )
