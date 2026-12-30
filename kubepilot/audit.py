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
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config


def path() -> Path:
    base = config.scope_dir() if config.simulated() else config.home_dir()
    return base / "audit.jsonl"


def _digest(line: bytes) -> str:
    return hashlib.sha256(line).hexdigest()


def _last_line(file: Path) -> bytes:
    """The whole last line, however long it is."""
    if not file.is_file():
        return b""
    with file.open("rb") as fh:
        start, tail = fh.seek(0, os.SEEK_END), b""
        while start > 0 and b"\n" not in tail.rstrip(b"\r\n"):
            step = min(65536, start)
            start = fh.seek(start - step)
            tail = fh.read(step) + tail
    return tail.rstrip(b"\r\n").rpartition(b"\n")[2]


def record(event: str, **fields: Any) -> dict[str, Any]:
    entry = {"ts": datetime.now(timezone.utc).isoformat(), "event": event,
             "cluster": config.scope(), **fields}
    if config.read_only():
        return entry
    file = path()
    with config.locked(file):
        entry["prev"] = _digest(_last_line(file))
        line = json.dumps(entry)
        with file.open("a+b") as fh:
            if fh.tell():
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":  # a write was cut short: keep it on its own line
                    fh.write(b"\n")
            fh.write(line.encode() + b"\n")
    # In-cluster, the pod's stdout is the audit view (`kubectl logs` / a log pipeline),
    # so the file on the volume is mirrored as structured JSON when asked.
    if os.environ.get("KUBEPILOT_LOG_JSON", "").lower() in ("1", "true", "yes"):
        print(f'{{"kubepilot_audit": {line}}}', file=sys.stdout, flush=True)
    return entry


def verify() -> tuple[int, int | None]:
    """Check the hash chain. Returns ``(entries, line number of the first break or None)``.

    Every entry must carry its link, the first one included. Accepting files without links
    as "old" would let someone strip them all and still pass."""
    file = path()
    if not file.is_file():
        return 0, None
    count, broken, previous = 0, None, b""
    with config.locked(file), file.open("rb") as fh:
        for count, raw in enumerate(fh, 1):
            line = raw.rstrip(b"\r\n")
            try:
                intact = json.loads(line)["prev"] == _digest(previous)
            except (ValueError, KeyError, TypeError):  # not JSON, not UTF-8, or no link
                intact = False
            if not intact and broken is None:
                broken = count
            previous = line
    return count, broken


def tail(limit: int = 20) -> list[dict[str, Any]]:
    file = path()
    if not file.is_file():
        return []
    with file.open(encoding="utf-8", errors="replace") as fh:
        lines = deque(fh, maxlen=max(0, limit))
    out: list[dict[str, Any]] = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def clear() -> None:
    p = path()
    if p.is_file():
        p.unlink()
