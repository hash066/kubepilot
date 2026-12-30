"""Applies a remediation Plan — for real (live), as a no-op preview (dry-run), or
as a narrated simulation (``--sim``).

Execution goes through one of two safe surfaces, never a shell:

* **Structured** — ``plan.action_spec`` is an :class:`actions.Action`; it is
  re-validated and compiled to fixed kubectl ``argv`` here.
* **Vetted strings** — manual skills carry ``commands:``; each goes through
  :func:`actions.safe_kubectl_argv`. One command that does not pass aborts the whole plan.

Before mutating a live object, a **reconcile guard** re-reads it and confirms that it is not
mid-rollout and not already at the desired state. Both surfaces go through it.

Returns a :class:`Result`. "Applied" means the workload became healthy afterwards: kubectl
accepting a change is not the same as the change working, and the two are never conflated.
The caller owns status transitions and audit records.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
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
    # Commands that reverse the change, fixed at the moment it was made. Empty if none was made.
    undo: list[str] = field(default_factory=list)
    changed: bool = False  # something was changed, also when `undo` could not be worked out

    @property
    def ok(self) -> bool:
        return self.outcome in (APPLIED, SATISFIED)


# Reconcile-guard outcomes.
_PROCEED, _SKIP, _SATISFIED, _REFUSE = "proceed", "skip", "satisfied", "refuse"


# kubectl argv, and the typed action it performs (None for a read-only step).
_Step = tuple[list[str], actions.Action | None]


def _resolve_steps(plan: Plan) -> list[_Step] | None:
    """Return the steps to run, or ``None`` if anything is unsafe."""
    try:
        if plan.action_spec:
            act = actions.Action.from_dict(plan.action_spec)
            return [(argv, act) for argv in act.compile()]
        return [(actions.safe_kubectl_argv(c), actions.mutation(c)) for c in plan.commands]
    except (actions.ActionError, actions.UnsafeCommand):
        return None


def _checks(plan: Plan, acts: list[actions.Action], log: list[str]) -> list[list[str]]:
    """The read-only commands that decide whether the change worked.

    Every changed workload gets a rollout check, also when the playbook or the model that
    wrote the plan forgot one: "accepted by the API server" is never reported as applied."""
    checks: list[list[str]] = []
    for command in plan.verify:
        try:
            if actions.mutation(command):
                raise actions.UnsafeCommand("a verify step must be read-only")
            checks.append(actions.safe_kubectl_argv(command))
        except actions.UnsafeCommand:
            log.append(f"skipped unsafe verify step: {command}")
    if not any("rollout" in argv for argv in checks):
        for act in acts:
            if act.target != "HorizontalPodAutoscaler":  # its bounds have no rollout
                ref = f"{actions.TARGET_KINDS[act.target]}/{act.workload}"
                checks.append(["kubectl", "-n", act.namespace, "rollout", "status", ref,
                               "--timeout=120s"])
    return checks


def _object(act: actions.Action) -> tuple[str, str, str]:
    return act.target, act.namespace, act.workload


def _undo_commands(plan: Plan, acts: list[actions.Action],
                   context: str | None) -> list[tuple[str, tuple[str, str, str] | None]]:
    """The playbook's rollback, pinned to the revision that is live right now, each command
    with the object it changes.

    A bare `rollout undo` means "the one before", so running it twice, or after somebody
    else's deploy, restores the wrong thing. If the live revision is unknown, there is no
    rollback to offer."""
    revisions: dict[str, str] = {}
    undo = list(plan.rollback)
    for act in acts:
        if act.target == "HorizontalPodAutoscaler" or act.verb == "scale":
            continue
        ref = f"{actions.TARGET_KINDS[act.target]}/{act.workload}"
        if act.target == "Deployment":
            live = cluster.get_resource("deployment", act.workload, act.namespace, context) or {}
            notes = (live.get("metadata") or {}).get("annotations") or {}
            revisions[f"{act.namespace}/{act.workload}"] = str(notes.get(cluster.REVISION, ""))
        if not plan.rollback:
            undo.append(f"kubectl -n {act.namespace} rollout undo {ref}")
    pinned: list[tuple[str, tuple[str, str, str] | None]] = []
    for command in undo:
        try:
            back = actions.mutation(command)
        except actions.UnsafeCommand:
            back = None
        if back and back.verb == "rollout_undo" and back.target == "Deployment" \
                and not back.params.get("to_revision"):
            revision = revisions.get(f"{back.namespace}/{back.workload}", "")
            if not revision.isdigit():
                continue
            command += f" --to-revision={revision}"
        pinned.append((command, _object(back) if back else None))
    return pinned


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
    acts = [act for _, act in steps if act]
    done = APPLIED if acts else INSPECTED

    if dry_run:
        return Result(done, [f"DRY RUN — would execute: {shlex.join(s)}" for s, _ in steps])

    if sim:
        log = [f"$ {shlex.join(s)}" for s, _ in steps]
        log.append("[sim] accepted by the API server (simulated).")
        if plan.verify and acts:
            log.append(f"[sim] verified: {plan.verify[0]}")
        return Result(done, log, undo=list(plan.rollback) if acts else [], changed=bool(acts))

    # ── live execution ───────────────────────────────────────────────────────
    log = []
    outcomes = []
    for act in acts:
        outcome, note = _reconcile_guard(act.to_dict(), context)
        if note:
            log.append(note)
        if outcome in (_SKIP, _REFUSE):
            return Result(DEFERRED if outcome == _SKIP else FAILED, log)
        outcomes.append(outcome)
    if outcomes and all(o == _SATISFIED for o in outcomes):
        return Result(SATISFIED, log)
    undo = _undo_commands(plan, acts, context)

    touched: set[tuple[str, str, str]] = set()

    def result(outcome: str) -> Result:
        """Only what really ran can be undone: a later step may never have been reached."""
        back = [c for c, obj in undo if touched and (obj is None or obj in touched)]
        return Result(outcome, log, undo=back, changed=bool(touched))

    for argv, act in steps:
        log.append(f"$ {shlex.join(argv)}")
        success, out = cluster.run_kubectl(argv, context=context)
        if out:
            log.append(out)
        if not success:
            log.append("command failed — aborting remaining steps")
            return result(FAILED)
        if act:
            touched.add(_object(act))
    if not acts:
        return Result(done, log)

    healthy = True
    log.append("— verifying —")
    for argv in _checks(plan, acts, log):
        log.append(f"$ {shlex.join(argv)}")
        # Outlast kubectl's own --timeout so we see its verdict instead of killing it.
        success, out = cluster.run_kubectl(argv, context=context, timeout=240)
        if out:
            log.append(out.splitlines()[-1] if "rollout" in argv else out)
        healthy = healthy and success
    if not healthy:
        log.append("the change was accepted, but the workload is not healthy yet")
        return result(FAILED)
    return result(done)


# ── reconcile guard ───────────────────────────────────────────────────────────
def _reconcile_guard(action_spec: dict[str, Any], context: str | None) -> tuple[str, str]:
    """Decide whether it is safe to mutate the live target right now.

    Returns ``(outcome, note)`` where outcome is proceed/skip/satisfied/refuse. If the live object
    cannot be read we do not touch it: acting blind is the one thing this guard exists for.
    """
    kind = action_spec.get("target", "")
    name = action_spec.get("workload", "")
    namespace = action_spec.get("namespace", "")
    res = actions.TARGET_KINDS.get(kind)
    if not res:
        return _REFUSE, f"{kind or 'this kind'} is not something KubePilot changes."

    live = cluster.get_resource(res, name, namespace, context)
    if live is None:
        return _SKIP, f"⏸ could not read {kind}/{name}, so it was left alone."

    if kind == "HorizontalPodAutoscaler":
        return _hpa_bounds(action_spec, live)

    # A rollback is how you get *out* of a rollout that is stuck half-way.
    if action_spec.get("verb") != "rollout_undo" and _mid_rollout(live):
        return _SKIP, (f"⏸ {kind}/{name} is mid-rollout (generation not yet observed / "
                       "replicas not converged) — deferring to the next pass.")
    if _already_satisfied(action_spec, live):
        return _SATISFIED, f"✓ {kind}/{name} already matches the desired state — no change needed."
    return _PROCEED, ""


def _hpa_bounds(action_spec: dict[str, Any], live: dict[str, Any]) -> tuple[str, str]:
    """A patch may set one replica bound; it has to fit the other one, which stays."""
    try:
        act = actions.Action.from_dict(action_spec)
        act.validate()
    except actions.ActionError as exc:
        return _REFUSE, str(exc)
    spec = live.get("spec") or {}
    wanted = act.params["_patch"]["spec"]
    low, high = (wanted.get(k, spec.get(k) or 1) for k in ("minReplicas", "maxReplicas"))
    if low > high:
        return _REFUSE, (f"this would leave {act.workload} with minReplicas {low} above "
                         f"maxReplicas {high}.")
    if all(spec.get(k) == v for k, v in wanted.items()):
        return _SATISFIED, f"✓ {act.workload} already has these bounds — no change needed."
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
        for k, v in actions.parse_kv(action_spec.get("params", {}).get(bag)).items():
            desired[f"{bag}:{k}"] = v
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
