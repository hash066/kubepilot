"""Root-cause analysis: turn a detected incident into a concrete remediation Plan.

Offline (default): match the incident ``reason`` to a skill and resolve the
skill's templated commands against the concrete incident. Zero dependencies, no
network, fully deterministic — ideal for ``--sim`` demos and air-gapped clusters.

Online (optional): if a control-plane API URL is configured, ask it about the incidents
the engine cannot explain by itself: application crashes and unmatched reasons. Anything a
model proposes is vetted like any other command string and always waits for a human.
"""

from __future__ import annotations

import json
import math
import re
import shlex
import urllib.error
import urllib.request
from typing import Any

from . import actions, cluster
from .models import Incident, Plan, clean_text
from .skills import Skill, SkillRegistry

# Reasons the deterministic engine identifies only as a *symptom* — the application
# root cause lives in the logs. These (and unmatched reasons) are the ONLY incidents
# ever escalated to the tier-two model; structured infra faults never are.
_OPAQUE_REASONS = {"CrashLoopBackOff", "HighRestarts"}

_MI = 2**20


def _spec_container(inc: Incident) -> dict[str, Any]:
    """Spec of the container at fault (falls back to the only one, never guesses)."""
    containers = inc.spec_excerpt.get("containers") or []
    for c in containers:
        if inc.container and c.get("name") == inc.container:
            return c
    return containers[0] if len(containers) == 1 else {}


def _resource(inc: Incident, bag: str, key: str) -> str:
    return str(((_spec_container(inc).get("resources") or {}).get(bag) or {}).get(key) or "")


def _mi(value: float) -> str:
    """Bytes as whole mebibytes, rounded up."""
    return f"{math.ceil(value / _MI)}Mi"


def bumped_mem(inc: Incident, factor: float = 1.5) -> str:
    """The container's memory limit times ``factor``, or "" if it has none to raise
    (then the *node* ran out of memory and a bigger number would not help)."""
    current = actions.parse_memory(_resource(inc, "limits", "memory"))
    return _mi(current * factor) if current else ""


def _container(inc: Incident) -> str:
    return inc.container or str(_spec_container(inc).get("name") or "")


def _sized_defaults(inc: Incident) -> dict[str, str]:
    """Requests/limits for a container that has none, from observed usage.

    Requests cover current usage, the memory limit is at least twice it, and nothing the
    owner already set is lowered. No CPU limit: throttling a healthy app is not a fix."""
    cpu_m, mem = inc.usage.get("cpu_m", 0), inc.usage.get("memory_bytes", 0)
    request = max(128 * _MI, mem, actions.parse_memory(_resource(inc, "requests", "memory")) or 0)
    # A request may not exceed a limit that is already there, so reuse that limit instead.
    cpu = (_resource(inc, "requests", "cpu") or _resource(inc, "limits", "cpu")
           or f"{max(100, cpu_m)}m")
    return {
        "cpu_request": cpu,
        "memory_request": _mi(request),
        "memory_limit": _mi(max(512 * _MI, 2 * mem, request)),
    }


def _placeholders(inc: Incident) -> dict[str, str]:
    kind = actions.TARGET_KINDS.get(inc.owner_kind, inc.owner_kind.lower() or "pod")
    new_mem = bumped_mem(inc)
    return {
        "namespace": inc.namespace,
        "workload": inc.workload,
        "resource": f"{kind}/{inc.workload}",
        "pod": inc.name,
        "name": inc.name,
        "container": _container(inc),
        "new_limit": new_mem,
        "new_value": new_mem,
        "previous_revision": str(inc.previous_revision or ""),
        **_sized_defaults(inc),
    }


def _fill(template: str, values: dict[str, str]) -> str:
    """Replace {key} placeholders; leave unknown ones untouched."""

    def repl(m: re.Match) -> str:
        key = m.group(1)
        return values.get(key, m.group(0))

    return re.sub(r"\{([a-z_]+)\}", repl, template)


def _fill_params(params: Any, values: dict[str, str]) -> Any:
    """Recursively fill {placeholders} inside structured action params."""
    if isinstance(params, str):
        return _fill(params, values)
    if isinstance(params, list):
        return [_fill_params(p, values) for p in params]
    if isinstance(params, dict):
        return {k: _fill_params(v, values) for k, v in params.items()}
    return params


def _not_applicable(inc: Incident, skill: Skill) -> str:
    """Why this skill's mechanical fix would be wrong *here* ("" if it applies)."""
    if skill.target == "Deployment" and inc.owner_kind not in actions.TARGET_KINDS:
        owner = f"a {inc.owner_kind}" if inc.owner_kind else "an unknown controller"
        return f"{inc.target} is run by {owner}, which KubePilot does not change"
    if skill.target in ("StatefulSet", "DaemonSet") and inc.owner_kind != skill.target:
        return f"the skill changes a {skill.target}, and {inc.target} does not belong to one"
    if skill.verb == "set_resources" and not inc.container:
        return "the finding does not name a single container to change"
    if skill.verb == "rollout_undo" and not inc.previous_revision:
        return f"no earlier revision of {inc.owner_kind} {inc.workload} is known to roll back to"
    if skill.verb == "patch" and "{container}" in str(skill.action_params) and not inc.container:
        return "the finding is not about a single container, so there is no safe patch"
    if inc.reason == "OOMKilled" and not bumped_mem(inc):
        return "the container has no memory limit, so the node ran out of memory, not the container"
    return ""


def _hold_reason(inc: Incident) -> str:
    """Why an otherwise auto-eligible fix must wait for a human."""
    if inc.opted_out:
        return f"{inc.workload} is annotated kubepilot.dev/auto=false"
    if inc.managed_by:
        return f"{inc.workload} is managed by {inc.managed_by}: change it in Git, or it is reverted"
    if inc.unconfirmed:
        return (f"{inc.workload} could not be read, so it is unknown whether Git manages it or "
                "it opted out")
    if inc.reason == "MissingLimits" and not inc.usage.get("memory_bytes"):
        return "no memory usage data (is metrics-server installed?), so a limit would be a guess"
    return ""


def plan_from_skill(inc: Incident, skill: Skill) -> Plan:
    values = _placeholders(inc)
    commands = [_fill(c, values) for c in skill.commands]
    action_spec: dict[str, Any] | None = None
    unsafe, why = False, ""
    action, summary = skill.action, skill.summary or f"Remediate {inc.reason} on {inc.target}"
    hold = _hold_reason(inc)

    if skill.is_structured:
        why = _not_applicable(inc, skill)
        if not why:
            # The safe path: compile a bounded, validated action to kubectl argv.
            params = _fill_params(skill.action_params, values)
            # Skills author a patch under the friendly `patch_json` key; the Action (and the
            # GitOps renderer) speak the canonical `patch`. Normalise at this boundary.
            if "patch_json" in params:
                params["patch"] = params.pop("patch_json")
            if skill.verb == "set_resources":
                params["container"] = _container(inc)
            # `target: Deployment` in a skill means "the workload that owns the pod". If that
            # is a StatefulSet or DaemonSet, act on that object, never on a namesake.
            target = inc.owner_kind if skill.target == "Deployment" else skill.target
            workload = inc.name if target == "HorizontalPodAutoscaler" else inc.workload
            try:
                act = actions.Action(verb=skill.verb, target=target, workload=workload,
                                     namespace=inc.namespace, params=params)
                argvs = act.compile()
                action_spec = act.to_dict()
                commands = [shlex.join(a) for a in argvs]  # display mirrors what executes
            except actions.ActionError as exc:
                why = f"the skill's action was rejected: {exc}"
        if action_spec is None:
            action, hold = "manual-review", why
            summary = f"No automatic fix: {why}."
            commands = [f"kubectl -n {inc.namespace} describe {inc.kind.lower()} {inc.name}"]
    else:
        # Manual skill: vet its command strings.
        unsafe = not actions.commands_safety(commands)[0]

    return Plan(
        skill=skill.name,
        action=action,
        summary=summary,
        root_cause=skill.root_cause,
        risk=skill.risk,
        auto=skill.auto and action_spec is not None,
        commands=commands,
        # A manual playbook keeps both, for the person who does the work.
        verify=[] if why else [_fill(c, values) for c in skill.verify],
        rollback=[] if why else [_fill(c, values) for c in skill.rollback],
        references=list(skill.references),
        confidence=0.8,
        source="skill",
        action_spec=action_spec,
        unsafe=unsafe,
        hold=hold,
    )


def _fallback_plan(inc: Incident) -> Plan:
    return Plan(
        skill="(none)",
        action="manual-review",
        summary=f"{inc.reason} on {inc.name} — no skill matched; manual review recommended.",
        root_cause=(
            f"Unclassified incident ({inc.reason}) on {inc.target}. No remediation "
            "skill is registered for this reason."
        ),
        risk="high",
        auto=False,
        commands=[f"kubectl -n {inc.namespace} describe pod {inc.name}"],
        verify=[f"kubectl -n {inc.namespace} get pod {inc.name}"],
        rollback=[],
        references=[],
        confidence=0.4,
        source="fallback",
    )


def _llm_plan(inc: Incident, api_url: str, api_key: str, tenant: str) -> Plan | None:
    """Best-effort RCA from the control-plane (OpenAI). Returns None on any failure."""
    from .loganalysis import scrub  # container messages can carry log tails: scrub them too

    payload = json.dumps(scrub.scrub_value(
        {
            "namespace": inc.namespace,
            "kind": inc.kind,
            "name": inc.name,
            "reason": inc.reason,
            "severity": inc.severity,
            "message": inc.message,
            "events": [],
            "container_statuses": inc.container_statuses,
            "spec_excerpt": inc.spec_excerpt,
            "metrics": {},
        }
    )).encode()
    req = urllib.request.Request(
        api_url.rstrip("/") + "/v1/k8s/diagnose",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Tenant-Id": tenant,
            **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return None
    rca = data.get("rca", data) if isinstance(data, dict) else None
    if not isinstance(rca, dict) or "root_cause" not in rca:
        return None
    remote_incident_id = str(data.get("incident_id", "")) if isinstance(data, dict) else ""
    rem = rca.get("remediation") or {}
    risk = rem.get("risk") if rem.get("risk") in ("low", "medium", "high") else "medium"
    cmds = [str(c) for c in (rem.get("commands") or [])][:8]
    # An LLM can hallucinate a destructive flag — vet every command it proposes.
    # Anything not a plain allowlisted kubectl call flags the plan so policy forces
    # a human, no matter what risk the model self-reported.
    unsafe = not actions.commands_safety(cmds)[0]
    return Plan(
        skill="llm",
        action=clean_text(rem.get("action") or "remediate"),
        summary=clean_text(rca.get("summary") or "").strip() or f"{inc.reason} diagnosed",
        root_cause=clean_text(rca.get("root_cause") or "").strip(),
        risk=risk,
        auto=False,  # a model never gets to approve its own idea
        commands=cmds,
        verify=[],
        rollback=[],
        references=[],
        confidence=float(rca.get("confidence") or 0.7),
        source="llm",
        unsafe=unsafe,
        remote_incident_id=remote_incident_id,
    )


def diagnose(
    inc: Incident,
    registry: SkillRegistry,
    *,
    use_llm: bool = False,
    api_url: str = "",
    api_key: str = "",
    tenant: str = "default",
) -> Plan:
    """Diagnose an incident -> Plan. The deterministic skill always runs; the control
    plane is asked only about what it cannot explain (opaque crashes, unmatched reasons)."""
    skill = registry.for_reason(inc.reason)
    plan = plan_from_skill(inc, skill) if skill else _fallback_plan(inc)
    if not (use_llm and api_url and should_analyze_logs(inc, plan)):
        return plan
    llm = _llm_plan(inc, api_url, api_key, tenant)
    if llm is None:
        return plan
    if plan.action_spec:
        # Keep the bounded, reversible fix and add the model's explanation to it.
        plan.root_cause = llm.root_cause or plan.root_cause
        plan.remote_incident_id = llm.remote_incident_id
        plan.source = "skill+llm"
        return plan
    return llm


def should_analyze_logs(inc: Incident, plan: Plan) -> bool:
    """True only for opaque application crashes / unmatched reasons — the narrow set
    where the deterministic engine cannot name the cause and logs are needed."""
    return inc.reason in _OPAQUE_REASONS or plan.source == "fallback"


def enrich_with_logs(
    inc: Incident,
    plan: Plan,
    *,
    sim: bool,
    context: str = "",
    api_url: str = "",
    api_key: str = "",
    tenant: str = "default",
    llm_base_url: str = "",
    llm_model: str = "",
    llm_key: str = "",
) -> tuple[Plan, list[str]]:
    """Attach a tier-two ``log_diagnosis`` to *opaque* crashes only.

    Returns ``(plan, notes)``; ``notes`` are human status lines (scrub notice + result)
    for the CLI to print. No-ops in ``--sim`` (no real logs), for non-opaque incidents,
    or when the provider is disabled/unavailable — keeping the deterministic path the
    zero-token default.
    """
    notes: list[str] = []
    if sim or not should_analyze_logs(inc, plan):
        return plan, notes

    from .loganalysis import scrub  # lazy: scrub is stdlib, router pulls the [llm] extra
    from .loganalysis.router import LogRCARouter

    router = LogRCARouter(api_url=api_url, api_key=api_key, tenant=tenant,
                          llm_base_url=llm_base_url, llm_model=llm_model, llm_key=llm_key)
    if router.name() == "off":
        return plan, notes

    raw = cluster.kubectl_logs(inc.namespace, inc.name, _container(inc), context=context or None)
    lines = scrub.prepare_logs(raw)
    if not lines:
        return plan, notes

    notes.append(f"[info] Scrubbing PII from {len(lines)} log line(s) before diagnosis…")
    diagnosis = router.analyze(lines, {
        "reason": inc.reason, "namespace": inc.namespace,
        "workload": inc.workload, "name": inc.name, "container": _container(inc),
    })
    if diagnosis is not None:
        plan.log_diagnosis = diagnosis.to_dict()
        notes.append(f"[logs] {diagnosis.reason}  ·  culprit {diagnosis.culprit_process}  ·  "
                     f"confidence {diagnosis.confidence}%  ·  via {router.name()}")
    return plan, notes
