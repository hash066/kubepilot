"""Deterministic incident detectors — pure functions over Kubernetes object dicts.

These take the exact shape returned by ``kubectl get pod -o json`` (and the live
client's ``to_dict()``), so the same code powers the live path and the offline
simulator. Detection is cheap and deterministic; *diagnosis* (the why + the fix)
is what the skills engine / LLM does.

Ported from the DevForge operator, kept as the testable core of KubePilot.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

# Reason -> default severity
SEVERITY = {
    "CrashLoopBackOff": "critical",
    "OOMKilled": "high",
    "ImagePullBackOff": "high",
    "ErrImagePull": "high",
    "CreateContainerConfigError": "high",
    "ProbeFailure": "medium",
    "StuckRollout": "high",
    "Unschedulable": "medium",
    "MissingLimits": "low",
    "OverProvisioned": "low",
    "PrivilegedPod": "high",
    "HighRestarts": "high",
    "HPAMisconfigured": "medium",
    "NodePressure": "high",
}

HIGH_RESTART_THRESHOLD = 5
# Five restarts over a year is not an incident: the last one has to be recent.
RECENT_RESTART_SECONDS = 3600
# A container that crashed this recently, and not for the first time, is still looping.
CRASH_WINDOW_SECONDS = 60
# The kubelet forgets a container's back-off after a run this long, and so do we.
BACKOFF_RESET_SECONDS = 600
# A pod gets this long to become ready before an unready probe counts as a fault.
PROBE_GRACE_SECONDS = 120

# Control-plane namespaces. Advisory findings (no limits, privileged) are normal there and
# are not reported; nothing in them is ever auto-remediated (see policy.py).
SYSTEM_NAMESPACES = ("kube-system", "kube-public", "kube-node-lease")


def pod_owner(pod: dict[str, Any]) -> tuple[str, str]:
    """``(kind, name)`` of the workload that controls this pod, from its ownerReferences.

    Never inferred from the pod name: `shop-db-0` belongs to StatefulSet `shop-db`, and
    cutting suffixes off the string gives `shop`, which may be somebody else's Deployment.
    A ReplicaSet resolves to its Deployment only through the pod-template-hash label the
    Deployment controller sets. A pod nobody controls is ``("Pod", name)``.
    """
    meta = pod.get("metadata", {}) or {}
    refs = meta.get("ownerReferences") or []
    ref = next((r for r in refs if r.get("controller")), None)
    if ref is None:
        return "Pod", meta.get("name", "unknown")
    kind, name = str(ref.get("kind", "")), str(ref.get("name", ""))
    if kind == "ReplicaSet":
        suffix = "-" + str((meta.get("labels") or {}).get("pod-template-hash") or "\0")
        if name.endswith(suffix) and len(name) > len(suffix):
            return "Deployment", name[: -len(suffix)]
    return kind, name


def _age_seconds(timestamp: Any, now: datetime) -> float | None:
    try:
        return (now - datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))).total_seconds()
    except (TypeError, ValueError):
        return None


def _within(timestamp: Any, seconds: float, now: datetime) -> bool:
    """True if this happened at most ``seconds`` ago. An unknown time does not count."""
    age = _age_seconds(timestamp, now)
    return age is not None and age <= seconds


def _waiting_reason(cs: dict[str, Any]) -> str | None:
    return ((cs.get("state") or {}).get("waiting") or {}).get("reason")


def _spec_excerpt(spec: dict[str, Any]) -> dict[str, Any]:
    containers = []
    for c in spec.get("containers", []) or []:
        containers.append(
            {
                "name": c.get("name"),
                "image": c.get("image"),
                "resources": c.get("resources", {}),
                "securityContext": c.get("securityContext", {}),
                "readinessProbe": c.get("readinessProbe"),
                "livenessProbe": c.get("livenessProbe"),
            }
        )
    return {
        "containers": containers,
        "volumes": [
            {"name": v.get("name"), "hostPath": v.get("hostPath")}
            for v in spec.get("volumes", []) or []
            if v.get("hostPath")
        ],
    }


def _mk(pod: dict[str, Any], reason: str, message: str = "",
        container: str = "") -> dict[str, Any]:
    meta = pod.get("metadata", {}) or {}
    spec = pod.get("spec", {}) or {}
    status = pod.get("status", {}) or {}
    owner_kind, workload = pod_owner(pod)
    return {
        "namespace": meta.get("namespace", "default"),
        "kind": "Pod",
        "name": meta.get("name", "unknown"),
        "workload": workload,
        "owner_kind": owner_kind,
        "container": container,
        "reason": reason,
        "severity": SEVERITY.get(reason, "medium"),
        "message": message,
        "container_statuses": status.get("containerStatuses", []) or [],
        "spec_excerpt": _spec_excerpt(spec),
    }


def _crash_looping(cs: dict[str, Any], spec: dict[str, Any], now: datetime) -> bool:
    """A crash loop caught between two `CrashLoopBackOff` reports.

    The kubelet can leave the container shown as `terminated` for much of the back-off, and
    each restart is briefly `running`. Going by the waiting reason alone misses those."""
    policy = spec.get("restartPolicy", "Always")
    if policy == "Never" or (cs.get("restartCount") or 0) < 2:
        return False
    state = cs.get("state") or {}
    run = state.get("terminated") or {}
    if not run:
        run = (cs.get("lastState") or {}).get("terminated") or {}
        age = _age_seconds(run.get("finishedAt"), now)
        if not state.get("running") or age is None or age > CRASH_WINDOW_SECONDS:
            return False
    if policy == "OnFailure" and not run.get("exitCode"):
        return False  # it finished its work
    # Restarts can be old. It is a loop only if this last run was short.
    start, end = (_age_seconds(run.get(k), now) for k in ("startedAt", "finishedAt"))
    return start is not None and end is not None and start - end <= BACKOFF_RESET_SECONDS


def scan_pod(pod: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
    """Return incident-context dicts for everything wrong with this pod."""
    now = now or datetime.now(timezone.utc)
    meta = pod.get("metadata", {}) or {}
    if meta.get("deletionTimestamp"):
        return []  # already on its way out, e.g. the old replica of a fix we just applied
    incidents: list[dict[str, Any]] = []
    spec = pod.get("spec", {}) or {}
    status = pod.get("status", {}) or {}
    container_statuses = status.get("containerStatuses", []) or []
    containers = spec.get("containers", []) or []
    by_name = {c.get("name"): c for c in containers}

    seen: set[tuple[str, str]] = set()

    def add(reason: str, message: str, container: str = "") -> None:
        if (reason, container) in seen:
            return
        seen.add((reason, container))
        incidents.append(_mk(pod, reason, message, container))

    for cs in container_statuses:
        name = str(cs.get("name") or "")
        waiting = _waiting_reason(cs)
        terminated = (cs.get("state") or {}).get("terminated") or {}
        last = (cs.get("lastState") or {}).get("terminated") or {}
        restarts = cs.get("restartCount", 0) or 0

        if "OOMKilled" in (terminated.get("reason"), last.get("reason")):
            # The crash loop / restart count is the *symptom* here. Reporting it separately
            # would queue a rollback for a container that just needs more memory.
            add("OOMKilled", f"Container {name} was OOMKilled", name)
        elif waiting in ("ImagePullBackOff", "ErrImagePull"):
            # One fault that the kubelet alternates between two names for.
            add("ImagePullBackOff", f"Cannot pull image for {name}", name)
        elif waiting == "CreateContainerConfigError":
            detail = ((cs.get("state") or {}).get("waiting") or {}).get("message") or ""
            add(waiting, f"Missing config/secret for {name}" + (f": {detail}" if detail else ""),
                name)
        elif waiting == "CrashLoopBackOff" or _crash_looping(cs, spec, now):
            add("CrashLoopBackOff", f"Container {name} is crash-looping", name)
        elif restarts >= HIGH_RESTART_THRESHOLD and _within(
                last.get("finishedAt"), RECENT_RESTART_SECONDS, now):
            add("HighRestarts", f"Container {name} restarted {restarts} times", name)
        elif (not cs.get("ready", True) and cs.get("started") is not False
              and (by_name.get(name) or {}).get("readinessProbe")):
            # `started: false` means a startup probe is still holding the readiness probe back.
            started = ((cs.get("state") or {}).get("running") or {}).get("startedAt")
            age = _age_seconds(started, now)
            delay = by_name[name]["readinessProbe"].get("initialDelaySeconds") or 0
            if age is not None and age > PROBE_GRACE_SECONDS + delay:
                add("ProbeFailure", f"Container {name} is running but its readiness probe "
                    f"has not passed for {int(age // 60)} min", name)

    if status.get("phase") == "Pending":
        for cond in status.get("conditions", []) or []:
            if cond.get("reason") == "Unschedulable":
                add("Unschedulable", cond.get("message", "Pod is unschedulable"))

    if status.get("phase") in ("Succeeded", "Failed") \
            or meta.get("namespace") in SYSTEM_NAMESPACES:
        return incidents  # the advisory checks below do not apply

    # Config / cost (advisory; only when no acute runtime fault present)
    if not incidents:
        for c in containers:
            if not ((c.get("resources") or {}).get("limits") or {}).get("memory"):
                name = str(c.get("name") or "")
                add("MissingLimits", f"Container {name} has no memory limit", name)
                break

    # Security smells
    for c in containers:
        sec = c.get("securityContext") or {}
        if sec.get("privileged") is True:
            add("PrivilegedPod", f"Container {c.get('name')} runs privileged",
                str(c.get("name") or ""))
            break
    else:
        # Reported without naming a container: turning off privileged mode would not change
        # either of these, so there is no patch to propose.
        pod_uid = (spec.get("securityContext") or {}).get("runAsUser")
        root = [c.get("name") for c in containers
                if (c.get("securityContext") or {}).get("runAsUser", pod_uid) == 0]
        if root:
            add("PrivilegedPod", f"Container {root[0]} is set to run as root (UID 0)")
        elif any(v.get("hostPath") for v in (spec.get("volumes") or [])):
            add("PrivilegedPod", "Pod mounts a hostPath volume")

    return incidents


def scan_node(node: dict[str, Any]) -> list[dict[str, Any]]:
    """Report a node under memory, disk or PID pressure."""
    name = (node.get("metadata", {}) or {}).get("name", "unknown")
    active = [c for c in (node.get("status", {}) or {}).get("conditions", []) or []
              if str(c.get("type", "")).endswith("Pressure") and c.get("status") == "True"]
    if not active:
        return []
    return [{
        "namespace": "cluster", "kind": "Node", "name": name, "workload": name,
        "owner_kind": "Node", "reason": "NodePressure", "severity": SEVERITY["NodePressure"],
        "message": "; ".join(f"{c['type']}: {c.get('message', '')}".rstrip(": ") for c in active),
        "container_statuses": [], "spec_excerpt": {},
    }]


_MISSING_REQUEST = re.compile(r"missing request for cpu(?: in| on)? container ([a-z0-9\-]+)")


def scan_hpa(hpa: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect a HorizontalPodAutoscaler that cannot scale the workload."""
    meta = hpa.get("metadata", {}) or {}
    spec = hpa.get("spec", {}) or {}
    status = hpa.get("status", {}) or {}
    name = meta.get("name", "unknown")
    ref = spec.get("scaleTargetRef") or {}
    target = ref.get("name") or name
    min_r, max_r = spec.get("minReplicas"), spec.get("maxReplicas")

    message: str | None = None
    for cond in status.get("conditions", []) or []:
        if cond.get("type") == "ScalingActive" and cond.get("status") == "False":
            message = cond.get("message") or cond.get("reason") or "HPA cannot read metrics"
            break
    if message is None and isinstance(min_r, int) and isinstance(max_r, int) and min_r > max_r:
        message = f"minReplicas ({min_r}) is greater than maxReplicas ({max_r})"
    if message is None and not max_r:
        message = "maxReplicas is unset or zero"
    if message is None:
        return []
    missing = _MISSING_REQUEST.search(message)
    return [
        {
            "namespace": meta.get("namespace", "default"),
            "kind": "HorizontalPodAutoscaler",
            "owner_kind": str(ref.get("kind") or ""),
            # Only named when the cause is a missing request: the one HPA fault with a
            # mechanical fix. Without it the plan stays an inspection for a human.
            "container": missing.group(1) if missing else "",
            "name": name,
            "workload": target,
            "reason": "HPAMisconfigured",
            "severity": SEVERITY["HPAMisconfigured"],
            "message": message,
            "container_statuses": [],
            "spec_excerpt": {},
        }
    ]


def scan_deployment_rollout(deployment: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect a stuck rollout from a Deployment's status conditions."""
    meta = deployment.get("metadata", {}) or {}
    status = deployment.get("status", {}) or {}
    for cond in status.get("conditions", []) or []:
        if cond.get("type") == "Progressing" and cond.get("reason") == "ProgressDeadlineExceeded":
            name = meta.get("name", "unknown")
            tmpl_spec = (deployment.get("spec", {}).get("template", {}) or {}).get("spec", {}) or {}
            return [
                {
                    "namespace": meta.get("namespace", "default"),
                    "kind": "Deployment",
                    "name": name,
                    "workload": name,
                    "owner_kind": "Deployment",
                    "reason": "StuckRollout",
                    "severity": SEVERITY["StuckRollout"],
                    "message": cond.get("message", "Rollout exceeded its progress deadline"),
                    "container_statuses": [],
                    "spec_excerpt": _spec_excerpt(tmpl_spec),
                }
            ]
    return []
