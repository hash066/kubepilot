"""Cluster source — where pod/deployment objects come from.

``--sim`` loads the bundled broken-workload fixtures (no cluster, no creds, runs
anywhere). Live mode shells out to ``kubectl ... -o json`` so KubePilot works
with any kubeconfig/context without a heavyweight client dependency.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import detectors
from .actions import TARGET_KINDS, parse_memory
from .models import Incident, Snapshot

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pods"
FIXTURES_HPA = Path(__file__).resolve().parent / "fixtures" / "hpa"
FIXTURE_CONTEXT = Path(__file__).resolve().parent / "fixtures" / "context.json"

REVISION = "deployment.kubernetes.io/revision"
_OPT_OUT = "kubepilot.dev/auto"
# Reasons whose fix is "go back one revision", so we need to know that one exists.
_ROLLBACK_REASONS = {"CrashLoopBackOff", "ImagePullBackOff", "StuckRollout"}

# Rough public-cloud on-demand pricing for cost estimates (clearly heuristic).
COST_PER_CPU_MONTH = 24.0
COST_PER_GB_MONTH = 3.2

_CPU_RE = re.compile(r"^(\d+)(m)?$")
_MEM_RE = re.compile(r"^(\d+)\s*(Mi|Gi|Ki|M|G|K)?$", re.IGNORECASE)


# The three workload kinds are listed in one call.
WORKLOADS = "deployments,statefulsets,daemonsets"

_WARNED: set[str] = set()
_UNREAD: set[str] = set()  # listings that failed during the current scan


class ClusterError(RuntimeError):
    pass


def _cpu_cores(v: str | None) -> float:
    if not v:
        return 0.0
    m = _CPU_RE.match(str(v).strip())
    if not m:
        return 0.0
    return int(m.group(1)) / 1000.0 if m.group(2) else float(m.group(1))


def _mem_gb(v: str | None) -> float:
    if not v:
        return 0.0
    m = _MEM_RE.match(str(v).strip())
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = (m.group(2) or "Mi").lower()
    factor = {"ki": 1 / 1024 / 1024, "mi": 1 / 1024, "gi": 1.0, "k": 1e-6, "m": 1e-3, "g": 1.0}
    return val * factor.get(unit, 1 / 1024)


def _kubectl_json(args: list[str], namespace: str | None, context: str | None) -> dict[str, Any]:
    cmd = ["kubectl", *args, "-o", "json"]
    if namespace:
        cmd += ["-n", namespace]
    else:
        cmd += ["-A"]
    if context:
        cmd += ["--context", context]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except FileNotFoundError as exc:
        raise ClusterError("kubectl not found on PATH. Use --sim, or install kubectl.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ClusterError("kubectl timed out talking to the cluster.") from exc
    if out.returncode != 0:
        raise ClusterError(out.stderr.strip() or "kubectl failed")
    return json.loads(out.stdout or "{}")


def load_pods(sim: bool, namespace: str | None = None, context: str | None = None) -> list[dict]:
    if sim:
        pods = []
        for path in sorted(FIXTURES.glob("*.json")):
            try:
                pods.append(json.loads(path.read_text(encoding="utf-8")))
            except ValueError:
                continue
        return pods
    return _kubectl_json(["get", "pods"], namespace, context).get("items", []) or []


def _optional(args: list[str], namespace: str | None, context: str | None) -> list[dict]:
    """List a resource that enriches a scan but must not break it (RBAC, missing API)."""
    try:
        return _kubectl_json(args, namespace, context).get("items", []) or []
    except ClusterError as exc:
        _UNREAD.add(args[-1])
        # Say so once: a check that silently did not run looks like a clean bill of health.
        if args[-1] not in _WARNED:
            _WARNED.add(args[-1])
            reason = (str(exc).splitlines() or ["unavailable"])[-1]
            what = ("no metrics-server, so usage-based fixes will wait for a human"
                    if "metrics" in args[-1]
                    else f"could not read {args[-1]}, related checks are skipped ({reason})")
            print(f"note: {what}", file=sys.stderr)
        return []


def load_workloads(sim: bool, namespace: str | None = None, context: str | None = None) -> list[dict]:
    if sim:
        return []  # fixtures are pod-level
    return _optional(["get", WORKLOADS], namespace, context)


def load_nodes(sim: bool, context: str | None = None) -> list[dict]:
    return [] if sim else _optional(["get", "nodes"], None, context)


def load_replicasets(sim: bool, namespace: str | None = None, context: str | None = None) -> list[dict]:
    if sim:
        return json.loads(FIXTURE_CONTEXT.read_text(encoding="utf-8"))["replicasets"]
    return _optional(["get", "replicasets"], namespace, context)


def load_pod_metrics(sim: bool, namespace: str | None = None, context: str | None = None) -> list[dict]:
    """Current per-container usage from metrics-server, or [] when it is not installed."""
    if sim:
        return json.loads(FIXTURE_CONTEXT.read_text(encoding="utf-8"))["pod_metrics"]
    return _optional(["get", "pods.metrics.k8s.io"], namespace, context)


def current_context() -> str:
    """The kubeconfig context commands would run against ("" if there is none)."""
    ok, out = run_kubectl(["kubectl", "config", "current-context"], timeout=10)
    return out.strip() if ok else ""


def load_hpas(sim: bool, namespace: str | None = None, context: str | None = None) -> list[dict]:
    if sim:
        hpas = []
        for path in sorted(FIXTURES_HPA.glob("*.json")):
            try:
                hpas.append(json.loads(path.read_text(encoding="utf-8")))
            except ValueError:
                continue
        return hpas
    return _optional(["get", "hpa"], namespace, context)


def _pod_cost(pod: dict) -> float:
    total = 0.0
    for c in (pod.get("spec", {}) or {}).get("containers", []) or []:
        res = c.get("resources") or {}
        req = res.get("requests") or res.get("limits") or {}
        total += _cpu_cores(req.get("cpu")) * COST_PER_CPU_MONTH
        total += _mem_gb(req.get("memory")) * COST_PER_GB_MONTH
    return total


def scan(
    sim: bool, namespace: str | None = None, context: str | None = None
) -> tuple[list[Incident], Snapshot]:
    """Detect every incident across the cluster and compute a health snapshot."""
    _UNREAD.clear()
    pods = load_pods(sim, namespace, context)
    workloads = load_workloads(sim, namespace, context)
    hpas = load_hpas(sim, namespace, context)

    incidents: list[Incident] = []
    unhealthy_pods = 0
    security_findings = 0
    monthly_cost = 0.0
    monthly_waste = 0.0

    for pod in pods:
        cost = _pod_cost(pod)
        monthly_cost += cost
        found = detectors.scan_pod(pod)
        acute = False
        for ctx in found:
            inc = Incident.from_context(ctx)
            incidents.append(inc)
            if inc.reason == "PrivilegedPod":
                security_findings += 1
            if inc.severity in ("critical", "high"):
                acute = True
            if inc.reason in ("MissingLimits", "OverProvisioned"):
                monthly_waste += cost * 0.3
        if acute:
            unhealthy_pods += 1

    for dep in workloads:
        if dep.get("kind") == "Deployment":
            for ctx in detectors.scan_deployment_rollout(dep):
                incidents.append(Incident.from_context(ctx))

    for hpa in hpas:
        for ctx in detectors.scan_hpa(hpa):
            incidents.append(Incident.from_context(ctx))

    if not namespace:
        for node in load_nodes(sim, context):
            for ctx in detectors.scan_node(node):
                incidents.append(Incident.from_context(ctx))

    incidents = _dedupe(incidents)
    _annotate(incidents, workloads)
    if WORKLOADS in _UNREAD:
        for inc in incidents:
            inc.unconfirmed = inc.owner_kind in TARGET_KINDS
    if any(i.reason in _ROLLBACK_REASONS and i.owner_kind == "Deployment" for i in incidents):
        _attach_revisions(incidents, load_replicasets(sim, namespace, context))
    if any(i.reason in ("MissingLimits", "HPAMisconfigured") for i in incidents):
        _attach_usage(incidents, pods, load_pod_metrics(sim, namespace, context))

    snap = Snapshot(
        pods_total=len(pods),
        pods_healthy=max(0, len(pods) - unhealthy_pods),
        monthly_cost_usd=round(monthly_cost, 2),
        monthly_waste_usd=round(monthly_waste, 2),
        security_findings=security_findings,
        unread=sorted(_UNREAD),
    )
    return incidents, snap


def _dedupe(incidents: list[Incident]) -> list[Incident]:
    """Fold the replicas of one workload showing the same fault into one incident."""
    out: dict[str, Incident] = {}
    for inc in incidents:
        if inc.id in out:
            out[inc.id].affected += 1
        else:
            out[inc.id] = inc
    return list(out.values())


def _annotate(incidents: list[Incident], workloads: list[dict]) -> None:
    """Record who owns each workload's desired state: GitOps, or a hands-off annotation."""
    index = {(w.get("kind"), w["metadata"].get("namespace"), w["metadata"]["name"]): w["metadata"]
             for w in workloads if (w.get("metadata") or {}).get("name")}
    containers = {(w.get("kind"), w["metadata"].get("namespace"), w["metadata"]["name"]):
                  w.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
                  for w in workloads if (w.get("metadata") or {}).get("name")}
    for inc in incidents:
        meta = index.get((inc.owner_kind, inc.namespace, inc.workload))
        if meta is None:
            continue
        if inc.kind == "HorizontalPodAutoscaler":
            key = (inc.owner_kind, inc.namespace, inc.workload)
            inc.spec_excerpt = {"containers": [
                {"name": c.get("name"), "resources": c.get("resources", {})}
                for c in containers[key]]}
        labels, notes = meta.get("labels") or {}, meta.get("annotations") or {}
        inc.opted_out = str(notes.get(_OPT_OUT, "")).lower() == "false"
        if "argocd.argoproj.io/tracking-id" in notes or "argocd.argoproj.io/instance" in labels:
            inc.managed_by = "argocd"
        elif any("toolkit.fluxcd.io/" in key for key in labels):
            inc.managed_by = "flux"


def _attach_revisions(incidents: list[Incident], replicasets: list[dict]) -> None:
    """Find the exact revision a rollback restores.

    A bare `rollout undo` *toggles*: run it twice and the broken revision is back. Naming
    the revision makes a repeat fail instead."""
    history: dict[tuple[str, str], list[int]] = {}
    for rs in replicasets:
        meta = rs.get("metadata", {}) or {}
        owner = next((r for r in meta.get("ownerReferences") or [] if r.get("controller")), {})
        rev = str((meta.get("annotations") or {}).get(REVISION, ""))
        if owner.get("kind") == "Deployment" and rev.isdigit():
            history.setdefault((meta.get("namespace", ""), owner["name"]), []).append(int(rev))
    for inc in incidents:
        if inc.reason in _ROLLBACK_REASONS and inc.owner_kind == "Deployment":
            revisions = sorted(history.get((inc.namespace, inc.workload), []))
            inc.previous_revision = revisions[-2] if len(revisions) > 1 else None


def _attach_usage(incidents: list[Incident], pods: list[dict], metrics: list[dict]) -> None:
    """Attach the highest current usage of the container across the workload's pods."""
    owners = {(p["metadata"].get("namespace"), p["metadata"].get("name")): detectors.pod_owner(p)
              for p in pods}
    peak: dict[tuple, dict[str, int]] = {}
    for m in metrics:
        meta = m.get("metadata", {}) or {}
        owner = owners.get((meta.get("namespace"), meta.get("name")))
        for c in m.get("containers", []) or []:
            usage = c.get("usage") or {}
            now = {"cpu_m": _cpu_millis(usage.get("cpu")),
                   "memory_bytes": parse_memory(usage.get("memory")) or 0}
            key = (meta.get("namespace"), owner, c.get("name"))
            old = peak.get(key, now)
            peak[key] = {k: max(v, old[k]) for k, v in now.items()}
    for inc in incidents:
        inc.usage = peak.get((inc.namespace, (inc.owner_kind, inc.workload), inc.container), {})


def _cpu_millis(v: Any) -> int:
    """metrics-server reports cpu in n(ano)/u(micro)/m(illi)cores or whole cores."""
    m = re.fullmatch(r"(\d+)([num]?)", str(v or "0"))
    if not m:
        return 0
    return -(-int(m.group(1)) * 1000 // {"n": 10**9, "u": 10**6, "m": 1000, "": 1}[m.group(2)])


def run_kubectl(argv: list[str], context: str | None = None, timeout: int = 60) -> tuple[bool, str]:
    """Execute a kubectl ``argv`` directly — no shell, ever.

    ``argv`` must start with ``kubectl``; the binary is invoked as a real argument
    vector (``shell=False``), so metacharacters in any element are inert data, not
    syntax. ``--context`` is injected as its own argv pair when requested.
    """
    if not argv or argv[0] != "kubectl":
        return False, "refusing to run a non-kubectl command"
    cmd = list(argv)
    if context and "--context" not in cmd:
        cmd = [cmd[0], "--context", context, *cmd[1:]]
    try:
        out = subprocess.run(cmd, shell=False, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return False, "kubectl not found on PATH. Use --sim, or install kubectl."
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s"
    ok = out.returncode == 0
    return ok, (out.stdout + out.stderr).strip()


def get_resource(
    kind: str, name: str, namespace: str, context: str | None = None
) -> dict[str, Any] | None:
    """Fetch one live resource as a typed object (``kubectl get -o json``).

    Returns ``None`` if it cannot be read — the caller treats that as "cannot
    confirm state" and does not mutate it.
    """
    try:
        return _kubectl_json(["get", kind, name], namespace, context)
    except ClusterError:
        return None


def kubectl_logs(
    namespace: str, pod: str, container: str | None = None, *,
    tail: int = 200, previous: bool = True, context: str | None = None,
) -> str:
    """Return recent container logs (best-effort) for tier-two log analysis."""
    argv = ["kubectl", "-n", namespace, "logs", pod, f"--tail={int(tail)}"]
    if container:
        argv += ["-c", container]
    if previous:
        argv.append("--previous")
    ok, out = run_kubectl(argv, context=context, timeout=30)
    if not ok and previous:  # no previous instance yet — fall back to current
        return kubectl_logs(namespace, pod, container, tail=tail, previous=False, context=context)
    return out if ok else ""
