"""Incident state store.

Persists incidents (and their plans/status) under ``~/.kubepilot/clusters/<context>/`` so
that ``scan`` -> ``incidents`` -> ``fix`` work across separate CLI invocations.
Keyed by incident id; re-scanning updates in place rather than duplicating.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import cluster, config
from .models import Incident


def _path() -> Path:
    return config.scope_dir() / "incidents.json"


# What a dry run would have stored. It has to see its own bookkeeping to decide correctly.
_preview: dict[str, dict[str, Any]] | None = None


def begin(read_only: bool) -> None:
    """Start a command: with ``read_only``, changes stay in this process."""
    global _preview
    config.set_read_only(read_only)
    _preview = None


def _load_raw() -> dict[str, dict[str, Any]]:
    if config.read_only() and _preview is not None:
        return _preview
    path = _path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _save_raw(data: dict[str, dict[str, Any]]) -> None:
    global _preview
    if config.read_only():
        _preview = data
    else:
        _replace(_path(), data)


def _replace(path: Path, data: Any) -> None:
    """Write atomically: a pod killed mid-write must not lose the history, and a reader must
    never see half a file."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def upsert(incident: Incident, plan: dict[str, Any] | None = None) -> None:
    with config.locked(_path()):
        data = _load_raw()
        existing = data.get(incident.id, {})
        record = incident.to_dict()
        # Preserve a previously stored plan / resolved status across re-scans.
        if plan is not None:
            record["plan"] = plan
        elif "plan" in existing:
            record["plan"] = existing["plan"]
        if "undo" in existing:
            record["undo"] = existing["undo"]
        # Preserve terminal/in-flight states across re-scans: a fresh scan always reports a
        # still-broken workload as "open", but if we already resolved it, are mid-remediation,
        # or have a PR in flight, keep that — otherwise the loop would re-act (e.g. open a
        # duplicate PR) every pass.
        if existing.get("status") in ("resolved", "remediating", "pr_opened",
                                          "awaiting_approval", "failed") \
                and incident.status == "open":
            record["status"] = existing["status"]
        data[incident.id] = record
        _save_raw(data)


# Which listing an incident kind comes from. Pods are not here: a scan that cannot list them
# fails as a whole.
_SOURCES = {"Deployment": cluster.WORKLOADS, "HorizontalPodAutoscaler": "hpa", "Node": "nodes"}


def sync(incidents: list[Incident], *, namespace: str | None, live: bool,
         unread: Iterable[str] = ()) -> None:
    """Fold a scan into the store. The cluster, not our memory, decides what is fixed.

    On a live cluster a fault that is still there is open again even if we once marked it
    resolved, and one that is gone is resolved no matter who fixed it. Except when its source
    is in ``unread``: not being able to look is not proof of health. The simulator's fixtures
    never change, so there a simulated fix has to stick."""
    if live:
        current = {i.id for i in incidents}
        with config.locked(_path()):
            data = _load_raw()
            for iid, rec in data.items():
                in_scope = not namespace or rec.get("namespace") == namespace
                if iid in current and rec.get("status") == "resolved":
                    rec["status"] = "open"
                    # It came back: the old explanation, and the old way back, may not apply.
                    rec.pop("plan", None)
                    rec.pop("undo", None)
                elif iid not in current and in_scope \
                        and _SOURCES.get(rec.get("kind", "")) not in unread:
                    rec["status"] = "resolved"
            _save_raw(data)
    for inc in incidents:
        upsert(inc)


# ── automatic attempts (the circuit breaker's memory) ─────────────────────────
def _attempts_path() -> Path:
    return config.scope_dir() / "attempts.json"


def _load_attempts() -> dict[str, list[str]]:
    try:
        data = json.loads(_attempts_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def recent_attempts(key: str, hours: int = 24) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    return sum(1 for ts in _load_attempts().get(key, []) if ts > cutoff)


def reserve_attempt(key: str, limit: int) -> str | None:
    """Count an automatic attempt *before* it runs, or refuse it at ``limit``.

    Returns the reservation, for :func:`release_attempt`, or ``None``. Checked and recorded under one lock, so two processes cannot both take the last one."""
    with config.locked(_path()):
        if recent_attempts(key) >= limit:
            return None
        data = _load_attempts()
        attempt = datetime.now(timezone.utc).isoformat()
        data[key] = [*data.get(key, []), attempt][-50:]
        _replace(_attempts_path(), data)
        return attempt


def release_attempt(key: str, attempt: str) -> None:
    """Give back a reserved attempt that changed nothing: that one, not another run's."""
    with config.locked(_path()):
        data = _load_attempts()
        kept = data.get(key, [])
        if attempt in kept:
            kept.remove(attempt)
        data[key] = kept
        _replace(_attempts_path(), data)


def set_status(incident_id: str, status: str, **extra: Any) -> None:
    with config.locked(_path()):
        data = _load_raw()
        if incident_id in data:
            data[incident_id]["status"] = status
            data[incident_id].update(extra)
            _save_raw(data)


def all_incidents() -> list[dict[str, Any]]:
    return list(_load_raw().values())


def get(incident_id: str) -> dict[str, Any] | None:
    return _load_raw().get(incident_id)


def find(prefix: str) -> dict[str, Any] | None:
    """Look up an incident by id prefix or by name substring."""
    data = _load_raw()
    if prefix in data:
        return data[prefix]
    for rec in data.values():
        if rec.get("id", "").startswith(prefix):
            return rec
    for rec in data.values():
        if prefix in rec.get("name", ""):
            return rec
    return None


def clear() -> None:
    for p in (_path(), _attempts_path()):
        p.unlink(missing_ok=True)
