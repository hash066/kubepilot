"""Root-cause analysis: turn a detected incident into a concrete remediation Plan.

Offline (default): match the incident ``reason`` to a skill and resolve the
skill's templated commands against the concrete incident. Zero dependencies, no
network, fully deterministic — ideal for ``--sim`` demos and air-gapped clusters.

Online (optional): if a control-plane API URL is configured, ask it for an
LLM-authored RCA (OpenAI GPT) and fall back to the skill on any failure.
"""

from __future__ import annotations

import json
import re
import shlex
import urllib.error
import urllib.request
from typing import Any

from . import actions, cluster
from .models import Incident, Plan
from .skills import Skill, SkillRegistry

# Reasons the deterministic engine identifies only as a *symptom* — the application
# root cause lives in the logs. These (and unmatched reasons) are the ONLY incidents
# ever escalated to the tier-two model; structured infra faults never are.
_OPAQUE_REASONS = {"CrashLoopBackOff", "HighRestarts"}

_MEM_RE = re.compile(r"(\d+)\s*(Mi|Gi|M|G)?", re.IGNORECASE)


def _current_mem_limit(inc: Incident) -> str | None:
    for c in inc.spec_excerpt.get("containers") or []:
        lim = (c.get("resources") or {}).get("limits") or {}
        if lim.get("memory"):
            return str(lim["memory"])
    return None


def bumped_mem(inc: Incident, factor: float = 1.5) -> str:
    current = _current_mem_limit(inc) or "256Mi"
    m = _MEM_RE.match(current.strip())
    if not m:
        return "512Mi"
    value = int(m.group(1))
    unit = (m.group(2) or "Mi").rstrip("iI").upper()
    return f"{int(value * factor)}{'Gi' if unit == 'G' else 'Mi'}"


def _container(inc: Incident) -> str:
    containers = inc.spec_excerpt.get("containers") or []
    if containers and containers[0].get("name"):
        return str(containers[0]["name"])
    if inc.container_statuses and inc.container_statuses[0].get("name"):
        return str(inc.container_statuses[0]["name"])
    return inc.workload


def _placeholders(inc: Incident) -> dict[str, str]:
    new_mem = bumped_mem(inc)
    return {
        "namespace": inc.namespace,
        "workload": inc.workload,
        "pod": inc.name,
        "container": _container(inc),
        "new_limit": new_mem,
        "new_value": new_mem,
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


def plan_from_skill(inc: Incident, skill: Skill) -> Plan:
    values = _placeholders(inc)
    commands = [_fill(c, values) for c in skill.commands]
    action_spec: dict[str, Any] | None = None
    unsafe = False

    if skill.is_structured:
        # The safe path: compile a bounded, validated action to kubectl argv.
        params = _fill_params(skill.action_params, values)
        # Skills author a patch under the friendly `patch_json` key; the Action (and the
        # GitOps renderer) speak the canonical `patch`. Normalise at this boundary so the
        # stored action_spec is consistent everywhere downstream.
        if "patch_json" in params:
            params["patch"] = params.pop("patch_json")
        act = actions.Action(
            verb=skill.verb,
            target=skill.target,
            workload=inc.workload,
            namespace=inc.namespace,
            params=params,
        )
        try:
            argvs = act.compile()
            action_spec = act.to_dict()
            commands = [shlex.join(a) for a in argvs]  # display mirrors what executes
        except actions.ActionError:
            action_spec = None  # malformed skill → fall back to (vetted) command strings
            unsafe = not actions.commands_safety(commands)[0]
    else:
        # Manual/legacy skill: vet its command strings (kubectl-only, no shell).
        unsafe = not actions.commands_safety(commands)[0]

    return Plan(
        skill=skill.name,
        action=skill.action,
        summary=skill.summary or f"Remediate {inc.reason} on {inc.target}",
        root_cause=skill.root_cause,
        risk=skill.risk,
        auto=skill.auto,
        commands=commands,
        verify=[_fill(c, values) for c in skill.verify],
        rollback=[_fill(c, values) for c in skill.rollback],
        references=list(skill.references),
        confidence=0.8,
        source="skill",
        action_spec=action_spec,
        unsafe=unsafe,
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
    payload = json.dumps(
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
    ).encode()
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
        action=str(rem.get("action") or "remediate"),
        summary=str(rca.get("summary") or "").strip() or f"{inc.reason} diagnosed",
        root_cause=str(rca.get("root_cause") or "").strip(),
        risk=risk,
        auto=(risk == "low" and not unsafe),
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
    """Diagnose an incident -> Plan. LLM path is attempted first when enabled,
    then we always have the deterministic skill path as a floor."""
    if use_llm and api_url:
        llm = _llm_plan(inc, api_url, api_key, tenant)
        if llm is not None:
            # Enrich verify/rollback from a matching skill if the LLM omitted them.
            skill = registry.for_reason(inc.reason)
            if skill and not llm.verify:
                values = _placeholders(inc)
                llm.verify = [_fill(c, values) for c in skill.verify]
                llm.rollback = llm.rollback or [_fill(c, values) for c in skill.rollback]
            return llm

    skill = registry.for_reason(inc.reason)
    if skill:
        return plan_from_skill(inc, skill)
    return _fallback_plan(inc)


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
