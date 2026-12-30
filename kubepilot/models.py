"""Shared dataclasses passed between detect -> diagnose -> plan -> remediate."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, asdict
from typing import Any

# Incident lifecycle
OPEN = "open"
DIAGNOSED = "diagnosed"
AWAITING_APPROVAL = "awaiting_approval"
PR_OPENED = "pr_opened"          # a GitOps PR carries the fix; waiting on human merge
REMEDIATING = "remediating"
RESOLVED = "resolved"
FAILED = "failed"

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean_text(value: Any) -> str:
    """Strip terminal control characters from text a workload or a model controls."""
    return _CONTROL.sub("", str(value))


@dataclass
class Incident:
    namespace: str
    kind: str
    name: str
    workload: str        # name of the controller that owns the pod (not a guess from its name)
    reason: str
    severity: str
    message: str = ""
    # Kind of that controller. Empty means "unknown", and an unknown owner is never mutated.
    owner_kind: str = ""
    container: str = ""      # the container at fault
    affected: int = 1        # pods of this workload showing the same fault
    # Set when something else owns the desired state, or the owner said hands off.
    managed_by: str = ""     # argocd | flux
    unconfirmed: bool = False  # the workload could not be read, so the two above are unknown
    opted_out: bool = False  # annotation kubepilot.dev/auto: "false"
    previous_revision: int | None = None        # Deployment revision a rollback would restore
    usage: dict[str, int] = field(default_factory=dict)  # observed {cpu_m, memory_bytes}
    container_statuses: list[dict[str, Any]] = field(default_factory=list)
    spec_excerpt: dict[str, Any] = field(default_factory=dict)
    status: str = OPEN
    id: str = ""

    def __post_init__(self) -> None:
        self.message = clean_text(self.message)
        if not self.id:
            # Identity is the *workload*, container and fault. Pod names change on every
            # rollout, and three crashing replicas are one incident, not three.
            owner = (f"{self.owner_kind}/{self.workload}" if self.kind == "Pod" and self.owner_kind
                     else f"{self.kind}/{self.name}")
            raw = f"{self.namespace}/{owner}/{self.container}/{self.reason}"
            self.id = hashlib.sha1(raw.encode()).hexdigest()[:10]

    @property
    def target(self) -> str:
        return f"{self.namespace}/{self.kind}/{self.name}"

    @classmethod
    def from_context(cls, ctx: dict[str, Any]) -> "Incident":
        return cls(
            namespace=ctx.get("namespace", "default"),
            kind=ctx.get("kind", "Pod"),
            name=ctx.get("name", "unknown"),
            workload=ctx.get("workload") or ctx.get("name", "unknown"),
            reason=ctx.get("reason", "Unknown"),
            severity=ctx.get("severity", "medium"),
            message=ctx.get("message", ""),
            owner_kind=ctx.get("owner_kind", ""),
            container=ctx.get("container", ""),
            container_statuses=ctx.get("container_statuses", []) or [],
            spec_excerpt=ctx.get("spec_excerpt", {}) or {},
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Plan:
    """A remediation plan: the matched skill resolved against a concrete incident."""

    skill: str
    action: str
    summary: str
    root_cause: str
    risk: str            # low | medium | high
    auto: bool           # skill is eligible for auto-remediation
    commands: list[str] = field(default_factory=list)
    verify: list[str] = field(default_factory=list)
    rollback: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    confidence: float = 0.75
    source: str = "skill"  # skill | llm | fallback
    # Structured remediation (the safe path): a serialised actions.Action, or None
    # for manual/legacy plans whose execution falls back to vetted command strings.
    action_spec: dict[str, Any] | None = None
    # True when a legacy command string could not be proven safe → policy forces APPROVE.
    unsafe: bool = False
    # Why this plan must wait for a human even though the skill is auto-eligible.
    hold: str = ""
    # Optional LLM log-analysis enrichment (reason / confidence / culprit_process).
    log_diagnosis: dict[str, Any] | None = None
    # Control-plane incident id when the LLM path registered this incident upstream —
    # lets the fleet uplink report the remediation outcome against it.
    remote_incident_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Snapshot:
    pods_total: int = 0
    pods_healthy: int = 0
    monthly_cost_usd: float = 0.0
    monthly_waste_usd: float = 0.0
    security_findings: int = 0
    unread: list[str] = field(default_factory=list)  # listings that failed, so were not checked

    @property
    def health_score(self) -> float:
        if self.pods_total == 0:
            return 100.0
        return 100.0 * self.pods_healthy / self.pods_total

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["health_score"] = round(self.health_score, 1)
        return d
