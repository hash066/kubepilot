"""Append-only audit trail.

Every decision and remediation is one JSON line in ``~/.kubepilot/audit.jsonl``. Each entry
carries the SHA-256 of the one before it, so editing, removing or reordering a past entry
breaks the chain and ``kubepilot audit --verify`` says where. The chain cannot show that the
*newest* entries were cut off; ship the pod's stdout to your log pipeline for that.

Simulated runs keep their own file, so a demo never touches the real trail.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config


def _path() -> Path:
    base = config.scope_dir() if config.scope() == "sim" else config.home_dir()
    return base / "audit.jsonl"


def _digest(line: str) -> str:
    return hashlib.sha256(line.encode()).hexdigest()


def _last_line(path: Path) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as fh:
        fh.seek(max(0, path.stat().st_size - 65536))
        lines = fh.read().decode("utf-8", "replace").splitlines()
    return lines[-1] if lines else ""


def record(event: str, **fields: Any) -> dict[str, Any]:
    path = _path()
    with config.locked(path):
        entry = {"ts": datetime.now(timezone.utc).isoformat(), "event": event,
                 "cluster": config.scope(), **fields, "prev": _digest(_last_line(path))}
        line = json.dumps(entry)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    # In-cluster, the pod's stdout is the audit view (`kubectl logs` / a log pipeline),
    # so the file on the volume is mirrored as structured JSON when asked.
    if os.environ.get("KUBEPILOT_LOG_JSON", "").lower() in ("1", "true", "yes"):
        print(f'{{"kubepilot_audit": {line}}}', file=sys.stdout, flush=True)
    return entry


def verify() -> tuple[int, int | None]:
    """Check the hash chain. Returns ``(entries, line number of the first break or None)``."""
    path = _path()
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    previous: str | None = None
    for number, line in enumerate(lines, 1):
        try:
            prev = json.loads(line).get("prev")
        except (ValueError, AttributeError):
            return len(lines), number
        # Entries written before the chain existed have no "prev"; once it starts, all must.
        chained = previous is not None and "prev" in json.loads(previous)
        if (prev is None and chained) or (prev is not None and prev != _digest(previous or "")):
            return len(lines), number
        previous = line
    return len(lines), None


def tail(limit: int = 20) -> list[dict[str, Any]]:
    path = _path()
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    out: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def clear() -> None:
    p = _path()
    if p.is_file():
        p.unlink()
