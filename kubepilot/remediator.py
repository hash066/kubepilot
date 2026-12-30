"""Applies a remediation Plan — for real (live), as a no-op preview (dry-run), or
as a narrated simulation (``--sim``).

Execution goes through one of two safe surfaces, never a shell:

* **Structured** — ``plan.action_spec`` is an :class:`actions.Action`; it is
  re-validated and compiled to fixed kubectl ``argv`` here.
* **Vetted strings** — manual skills carry ``commands:``; each goes through
  :func:`actions.safe_kubectl_argv`. One command that does not pass aborts the whole plan.

Before mutating a live workload, a **reconcile guard** confirms the resource is not
mid-rollout and is not already at the desired state.

Returns a :class:`Result`. "Applied" means the workload became healthy afterwards: kubectl
accepting a change is not the same as the change working, and the two are never conflated.
The caller owns status transitions and audit records.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Any

from . import actions, cluster
from .models import Plan

# Result outcomes.
APPLIED = "applied"        # changed, and verified healthy
FAILED = "failed"          # refused, rejected by the API server, or not healthy afterwards
DEFERRED = "deferred"      # not attempted now, try again next pass
SATISFIED = "satisfied"    # already in the desired state
INSPECTED = "inspected"    # only read-only commands ran, nothing was fixed


@dataclass
class Result:
    outcome: str
    log: list[str]

    @property
    def ok(self) -> bool:
        return self.outcome in (APPLIED, SATISFIED)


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
) -> Result:
    steps = _resolve_steps(plan)
    if steps is None:
        return Result(FAILED, ["refusing to execute: this plan contains a command that is not a "
                               "safe, allowlisted kubectl call. Apply it by hand after review."])
    if not steps:
        return Result(FAILED, ["No commands to run for this plan."])
    mutates = bool(plan.action_spec) or any(actions.is_mutating(c) for c in plan.commands)
    done = APPLIED if mutates else INSPECTED

    if dry_run:
        return Result(done, [f"DRY RUN — would execute: {shlex.join(s)}" for s in steps])

    if sim:
        log = [f"$ {shlex.join(s)}" for s in steps]
        log.append("[sim] accepted by the API server (simulated).")
        if plan.verify:
            log.append(f"[sim] verified: {plan.verify[0]}")
        return Result(done, log)

    # ── live execution ───────────────────────────────────────────────────────
    log = []
    if plan.action_spec:
        outcome, note = _reconcile_guard(plan.action_spec, context)
        if note:
            log.append(note)
        if outcome == _SKIP:
            return Result(DEFERRED, log)
        if outcome == _SATISFIED:
            return Result(SATISFIED, log)

    for argv in steps:
        log.append(f"$ {shlex.join(argv)}")
        success, out = cluster.run_kubectl(argv, context=context)
        if out:
            log.append(out)
        if not success:
            log.append("command failed — aborting remaining steps")
            return Result(FAILED, log)

    healthy = True
    if plan.verify:
        log.append("— verifying —")
    for command in plan.verify:
        try:
            argv = actions.safe_kubectl_argv(command)
            if actions.is_mutating(command):
                raise actions.UnsafeCommand("a verify step must be read-only")
        except actions.UnsafeCommand:
            log.append(f"skipped unsafe verify step: {command}")
            continue
        log.append(f"$ {shlex.join(argv)}")
        # Outlast kubectl's own --timeout so we see its verdict instead of killing it.
        success, out = cluster.run_kubectl(argv, context=context, timeout=240)
        if out:
            log.append(out.splitlines()[-1] if "rollout status" in command else out)
        healthy = healthy and success
    if not healthy:
        log.append("the change was accepted, but the workload is not healthy yet")
        return Result(FAILED, log)
    return Result(done, log)


# ── reconcile guard ───────────────────────────────────────────────────────────
def _reconcile_guard(action_spec: dict[str, Any], context: str | None) -> tuple[str, str]:
    """Decide whether it is safe to mutate the live target right now.

    Returns ``(outcome, note)`` where outcome is proceed/skip/satisfied. If the live object
    cannot be read we do not touch it: acting blind is the one thing this guard exists for.
    """
    kind = action_spec.get("target", "")
    name = action_spec.get("workload", "")
    namespace = action_spec.get("namespace", "")
    res = actions.TARGET_KINDS.get(kind)
    if not res or kind == "HorizontalPodAutoscaler":
        return _PROCEED, ""  # nothing to reconcile for HPAs / unknown kinds

    live = cluster.get_resource(res, name, namespace, context)
    if live is None:
        return _SKIP, f"⏸ could not read {kind}/{name}, so it was left alone."

    # A rollback is how you get *out* of a rollout that is stuck half-way.
    if action_spec.get("verb") != "rollout_undo" and _mid_rollout(live):
        return _SKIP, (f"⏸ {kind}/{name} is mid-rollout (generation not yet observed / "
                       "replicas not converged) — deferring to the next pass.")
    if _already_satisfied(action_spec, live):
        return _SATISFIED, f"✓ {kind}/{name} already matches the desired state — no change needed."
    return _PROCEED, ""


def _mid_rollout(live: dict[str, Any]) -> bool:
    """True while the controller is still replacing pods.

    Unavailable replicas alone do not count: an OOM-looping Deployment is *permanently*
    unavailable, and waiting for it to recover before fixing it would wait forever. A rollout
    past its progress deadline is stuck, not in progress."""
    meta, status = live.get("metadata", {}) or {}, live.get("status", {}) or {}
    gen, obs = meta.get("generation"), status.get("observedGeneration")
    if isinstance(gen, int) and isinstance(obs, int) and obs < gen:
        return True
    if any(c.get("reason") == "ProgressDeadlineExceeded" for c in status.get("conditions") or []):
        return False
    if live.get("kind") == "DaemonSet":
        want, updated = status.get("desiredNumberScheduled"), status.get("updatedNumberScheduled")
    else:
        want, updated = status.get("replicas"), status.get("updatedReplicas", 0)
    return isinstance(want, int) and isinstance(updated, int) and updated < want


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
    wanted = action_spec.get("params", {}).get("container")
    containers = [c for c in containers if c.get("name") == wanted]
    if not containers:
        return False
    for c in containers:
        res = c.get("resources", {}) or {}
        for key, want in desired.items():
            bag, rk = key.split(":", 1)
            if (res.get(bag, {}) or {}).get(rk) != want:
                return False
    return True
