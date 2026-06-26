"""Applies a remediation Plan — for real (live), as a no-op preview (dry-run), or
as a narrated simulation (``--sim``).

Execution goes through one of two safe surfaces, never a shell:

* **Structured** — ``plan.action_spec`` is an :class:`actions.Action`; it is
  re-validated and compiled to fixed kubectl ``argv`` here.
* **Vetted legacy** — older/manual skills carry ``commands:`` strings; each is run
  through :func:`actions.safe_kubectl_argv`, which rejects anything that is not a
  plain, allowlisted kubectl call. A command that cannot be proven safe aborts the
  apply (the policy gate already routed such plans to a human).

Before mutating a live workload, a **reconcile guard** confirms the resource is not
mid-rollout and is not already at the desired state — closing the race-condition and
re-apply loops the previous version had.

Returns ``(ok, log_lines)``. The caller owns status transitions and audit records.
"""

from __future__ import annotations

import shlex
from typing import Any

from . import actions, cluster
from .models import Plan

# Reconcile-guard outcomes.
_PROCEED, _SKIP, _SATISFIED = "proceed", "skip", "satisfied"


def _resolve_steps(plan: Plan) -> list[list[str]] | None:
    """Return the kubectl argv steps to run, or ``None`` if anything is unsafe."""
    if plan.action_spec:
        try:
            return actions.Action.from_dict(plan.action_spec).compile()
        except actions.ActionError:
            return None
    steps: list[list[str]] = []
    for command in plan.commands:
        try:
            steps.append(actions.safe_kubectl_argv(command))
        except actions.UnsafeCommand:
            return None
    return steps


def apply(
    plan: Plan,
    *,
    sim: bool,
    dry_run: bool,
    context: str | None = None,
) -> tuple[bool, list[str]]:
    steps = _resolve_steps(plan)
    if steps is None:
        return False, ["refusing to execute — this plan contains a command that is not a "
                       "safe, allowlisted kubectl call. Apply it manually after review."]
    if not steps:
        return False, ["No commands to run for this plan."]

    if dry_run:
        return True, [f"DRY RUN — would execute: {shlex.join(s)}" for s in steps]

    if sim:
        log = [f"$ {shlex.join(s)}" for s in steps]
        log.append("[sim] accepted by the API server (simulated).")
        if plan.verify:
            log.append(f"[sim] verified: {plan.verify[0]}")
        return True, log

    # ── live execution ───────────────────────────────────────────────────────
    log: list[str] = []
    if plan.action_spec:
        outcome, note = _reconcile_guard(plan.action_spec, context)
        if note:
            log.append(note)
        if outcome in (_SKIP, _SATISFIED):
            return True, log  # deferred or already-correct — not a failure

    ok = True
    for argv in steps:
        log.append(f"$ {shlex.join(argv)}")
        success, out = cluster.run_kubectl(argv, context=context)
        if out:
            log.append(out)
        if not success:
            ok = False
            log.append("command failed — aborting remaining steps")
            break

    if ok and plan.verify:
        log.append("— verifying —")
        for command in plan.verify:
            try:
                argv = actions.safe_kubectl_argv(command)
            except actions.UnsafeCommand:
                log.append(f"skipped unsafe verify step: {command}")
                continue
            log.append(f"$ {shlex.join(argv)}")
            success, out = cluster.run_kubectl(argv, context=context, timeout=120)
            if out:
                log.append(out)
    return ok, log


# ── reconcile guard ───────────────────────────────────────────────────────────
def _reconcile_guard(action_spec: dict[str, Any], context: str | None) -> tuple[str, str]:
    """Decide whether it is safe to mutate the live target right now.

    Returns ``(outcome, note)`` where outcome is proceed/skip/satisfied.
    Fail-open to *proceed* only when the workload is confirmed stable; if we cannot
    read the resource we proceed (the mutation itself is declarative and idempotent),
    but if we can see it is mid-rollout we defer.
    """
    kind = action_spec.get("target", "")
    name = action_spec.get("workload", "")
    namespace = action_spec.get("namespace", "")
    res = actions.TARGET_KINDS.get(kind)
    if not res or kind == "HorizontalPodAutoscaler":
        return _PROCEED, ""  # nothing to reconcile for HPAs / unknown kinds

    live = cluster.get_resource(res, name, namespace, context)
    if live is None:
        return _PROCEED, ""  # cannot confirm — declarative apply is safe to retry

    if _mid_rollout(live):
        return _SKIP, (f"⏸ {kind}/{name} is mid-rollout (generation not yet observed / "
                       "replicas not converged) — deferring to the next pass.")
    if _already_satisfied(action_spec, live):
        return _SATISFIED, f"✓ {kind}/{name} already matches the desired state — no change needed."
    return _PROCEED, ""


def _mid_rollout(live: dict[str, Any]) -> bool:
    meta, status = live.get("metadata", {}) or {}, live.get("status", {}) or {}
    gen, obs = meta.get("generation"), status.get("observedGeneration")
    if isinstance(gen, int) and isinstance(obs, int) and obs < gen:
        return True
    replicas = status.get("replicas")
    updated = status.get("updatedReplicas")
    if isinstance(replicas, int) and isinstance(updated, int) and updated < replicas:
        return True
    return bool(status.get("unavailableReplicas"))


def _already_satisfied(action_spec: dict[str, Any], live: dict[str, Any]) -> bool:
    """Exact-match idempotency for set_resources (the main auto verb).

    After the bump is applied once, the live limits equal the desired limits, so the
    next loop pass sees a match and skips — no churn. Other verbs are not short-
    circuited here (a rollout restart/undo is intentionally re-runnable)."""
    if action_spec.get("verb") != "set_resources":
        return False
    desired: dict[str, str] = {}
    for bag in ("requests", "limits"):
        for item in action_spec.get("params", {}).get(bag, []) or []:
            if "=" in str(item):
                k, v = str(item).split("=", 1)
                desired[f"{bag}:{k.strip()}"] = v.strip()
    if not desired:
        return False
    containers = (((live.get("spec", {}) or {}).get("template", {}) or {})
                  .get("spec", {}) or {}).get("containers", []) or []
    if not containers:
        return False
    for c in containers:
        res = c.get("resources", {}) or {}
        for key, want in desired.items():
            bag, rk = key.split(":", 1)
            if (res.get(bag, {}) or {}).get(rk) != want:
                return False
    return True
