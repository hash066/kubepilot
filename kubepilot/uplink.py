"""Fleet telemetry uplink — the open-core → SaaS boundary.

The standalone CLI/operator is fully local. *Optionally*, when a control-plane URL and a
``cluster_id`` are configured, KubePilot reports what it sees and does to a control plane
([services/control-plane]) so a **multi-cluster dashboard** can aggregate many clusters into
one fleet view. This is what turns "it heals your cluster" into "it heals your fleet, and you
can see it" — the paid layer. The agent stays free; the aggregate view is the product.

What is reported (only when :meth:`Config.uplink_enabled`):
* **snapshots** — per-cluster health / cost / security counts, every loop pass → ``POST /snapshot``
  (the ``cluster`` field carries the fleet identity).
* **remediations** — outcomes for incidents the control plane already knows about (the LLM
  ``/diagnose`` path returns an ``incident_id``) → ``POST /remediate``.

Design (identical constraints to :mod:`gitops` / :mod:`loganalysis.remote`):
* **Stdlib only** (``urllib``) — no new dependency, core stays zero-dep.
* **Off by default** — no ``cluster_id`` ⇒ nothing is ever sent; the CLI never phones home.
* **Defensive** — every call returns a bool and swallows all errors, so telemetry can never
  slow down or break the remediation loop.

Not yet reported: incidents diagnosed by the *offline* engine (the control plane has no
plain incident-ingest endpoint — incidents are created by ``/diagnose``). Adding
``POST /v1/k8s/incidents`` upstream is the next step so offline clusters sync fully too.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

# RemediateReport.status is a closed set upstream — map our booleans onto it.
_APPLIED, _FAILED = "applied", "failed"


class UplinkClient:
    """POSTs fleet telemetry to a control plane. Best-effort; never raises."""

    def __init__(self, api_url: str, *, api_key: str = "", tenant: str = "default",
                 cluster_id: str = "default", timeout: int = 10) -> None:
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.tenant = tenant
        self.cluster_id = cluster_id
        self.timeout = timeout

    def report_snapshot(self, snapshot: dict[str, Any], *, open_incidents: int = 0) -> bool:
        """Send one cluster health snapshot. Maps :class:`models.Snapshot` → ClusterSnapshotIn."""
        payload = {
            "cluster": self.cluster_id,
            "pods_total": int(snapshot.get("pods_total", 0)),
            "pods_healthy": int(snapshot.get("pods_healthy", 0)),
            "health_score": float(snapshot.get("health_score", 100.0)),
            "monthly_cost_usd": float(snapshot.get("monthly_cost_usd", 0.0)),
            "monthly_waste_usd": float(snapshot.get("monthly_waste_usd", 0.0)),
            "security_findings": int(snapshot.get("security_findings", 0)),
            "detail": {"open_incidents": int(open_incidents)},
        }
        return self._post("/v1/k8s/snapshot", payload) is not None

    def report_incident(self, incident: dict[str, Any], plan: dict[str, Any]) -> str | None:
        """Register a detected + locally-diagnosed incident upstream. Returns its control-plane
        id (used to report the remediation outcome), or ``None`` on any failure."""
        ns = incident.get("namespace", "")
        kind = incident.get("kind", "Pod")
        name = incident.get("name", "")
        payload = {
            "cluster": self.cluster_id,
            "namespace": ns, "kind": kind, "name": name,
            "reason": incident.get("reason", "Unknown"),
            "severity": incident.get("severity", "high"),
            "status": incident.get("status", "detected"),
            "summary": plan.get("summary", ""),
            "root_cause": plan.get("root_cause", ""),
            "confidence": float(plan.get("confidence", 0.0)),
            "action": plan.get("action", "none"),
            "target": f"{ns}/{kind}/{name}",
            "risk": plan.get("risk", "low"),
        }
        data = self._post("/v1/k8s/incidents", payload)
        return data.get("incident_id") if isinstance(data, dict) else None

    def report_remediation(self, incident_id: str, *, action: str, target: str,
                           ok: bool, detail: str = "") -> bool:
        """Report a remediation outcome for an incident the control plane already tracks."""
        if not incident_id:
            return False
        payload = {
            "incident_id": incident_id,
            "action": action or "none",
            "target": target,
            "status": _APPLIED if ok else _FAILED,
            "detail": detail,
        }
        return self._post("/v1/k8s/remediate", payload) is not None

    # -- transport ------------------------------------------------------------
    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """POST JSON; return the parsed response dict on success, ``None`` on any failure."""
        headers = {"Content-Type": "application/json", "X-Tenant-Id": self.tenant}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            f"{self.api_url}{path}", data=json.dumps(payload).encode(),
            method="POST", headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                raw = resp.read().decode()
            return json.loads(raw) if raw else {}
        except (urllib.error.URLError, OSError, ValueError):
            return None  # telemetry is best-effort — never break the loop


def from_config(cfg: Any) -> UplinkClient | None:
    """Build an :class:`UplinkClient` from config, or ``None`` when the uplink is off."""
    if not cfg.uplink_enabled():
        return None
    return UplinkClient(cfg.api_url, api_key=cfg.api_key, tenant=cfg.tenant_id,
                        cluster_id=cfg.cluster_id)
