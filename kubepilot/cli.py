"""KubePilot command-line interface.

    kubepilot status | scan | diagnose | plan | fix | loop | watch
             | incidents | skills | policy | config | demo

Global flags (accepted in any position): --sim, -n/--namespace, --context, --json
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from dataclasses import dataclass, replace
from typing import Any

from . import (
    __version__, audit, cluster, colors, config as cfgmod, gitops, metrics, notify, rca,
    state, uplink,
)
from .config import Config
from .models import PR_OPENED, Incident, Plan
from .policy import APPROVE, AUTO, RemediationPolicy
from .remediator import DEFERRED, INSPECTED, SATISFIED, Result, apply as apply_plan
from .skills import SkillRegistry

# Set by SIGTERM so the in-cluster loop exits cleanly on a Deployment rollout.
_STOP = False


def _on_sigterm(_signum: int, _frame: Any) -> None:
    global _STOP
    _STOP = True


# Loop statuses we treat as "already handled" — don't re-diagnose or re-act on them.
_HANDLED = {"resolved", PR_OPENED}

GLOBAL_FLAGS = {"--sim", "--json"}
GLOBAL_VALUE_FLAGS = {"-n", "--namespace", "--context"}

_SEV_RANK = {"low": 1, "medium": 2, "high": 3, "critical": 4}

_CONFIG_TEMPLATE = """\
# KubePilot configuration  (~/.kubepilot/config.toml)
# Everything here is optional — with no config KubePilot runs fully offline
# against the deterministic skills engine.

# Point at a control plane to get a model's explanation of opaque application crashes.
# api_url = "http://localhost:8000"
# api_key = ""
tenant_id = "default"

# Fleet uplink (open-core → SaaS): name this cluster to report its health snapshots to
# the control plane above, so a multi-cluster dashboard can aggregate the fleet. Off until
# BOTH api_url and cluster_id are set — the core never phones home by default.
# cluster_id = "prod-eu-1"

# Force the LLM path on/off (defaults on when api_url is set).
# use_llm = false

# Hybrid write model — open a PR for medium/high-risk fixes instead of mutating the
# cluster directly. The PR path is live only when git_repo is set AND a GITHUB_TOKEN is
# in the environment (a mounted Secret in-cluster); the token is never read from here.
# git_repo = "owner/cluster-config"
# git_base_branch = "main"
# git_manifest_path = "clusters/{namespace}/{workload}.patch.json"

# Tier-two AI log RCA (opt-in, bring-your-own key). Point at any OpenAI-compatible
# endpoint — Nebius AI Studio, OpenAI, Together, a local vLLM. The deterministic engine
# stays the default; AI engages only when all three are set (key via KUBEPILOT_LLM_KEY env).
# llm_base_url = "https://api.studio.nebius.ai/v1"
# llm_model = "Qwen/Qwen2.5-Coder-7B-Instruct"

# Integrations (integration-first): show up in the tools you already run. The running loop
# serves Prometheus metrics on metrics_port; events fire to Slack / a generic webhook (URLs
# via KUBEPILOT_SLACK_WEBHOOK / KUBEPILOT_WEBHOOK_URL env — secrets, not stored here).
# metrics_port = 9095
"""


# ── runtime context ──────────────────────────────────────────────────────────
@dataclass
class Ctx:
    sim: bool = False
    json_out: bool = False
    namespace: str | None = None
    context: str | None = None
    cfg: Config = None  # type: ignore[assignment]
    registry: SkillRegistry = None  # type: ignore[assignment]
    policy: RemediationPolicy = None  # type: ignore[assignment]
    uplink: Any = None  # fleet telemetry client, or None (sim / not configured)
    notifier: Any = None  # webhook notifier, or None (sim / not configured)


def _report_snapshot(ctx: "Ctx", snap: Any, open_incidents: int) -> None:
    """Best-effort fleet snapshot report (no-op when the uplink is off / in --sim)."""
    if ctx.uplink is not None:
        ctx.uplink.report_snapshot(snap.to_dict(), open_incidents=open_incidents)


def _update_metrics(ctx: "Ctx", snap: Any, open_incidents: int) -> None:
    """Refresh the Prometheus gauges from the latest scan (no-op unless the server is up)."""
    c = ctx.cfg.cluster_id or "local"
    d = snap.to_dict()
    metrics.set_gauge("kubepilot_cluster_health_score", d.get("health_score", 100.0), cluster=c)
    metrics.set_gauge("kubepilot_pods_total", d.get("pods_total", 0), cluster=c)
    metrics.set_gauge("kubepilot_pods_healthy", d.get("pods_healthy", 0), cluster=c)
    metrics.set_gauge("kubepilot_open_incidents", open_incidents, cluster=c)
    metrics.set_gauge("kubepilot_monthly_cost_usd", d.get("monthly_cost_usd", 0.0), cluster=c)
    metrics.set_gauge("kubepilot_monthly_waste_usd", d.get("monthly_waste_usd", 0.0), cluster=c)
    metrics.set_gauge("kubepilot_security_findings", d.get("security_findings", 0), cluster=c)


def _emit_json(obj: Any) -> None:
    import json

    print(json.dumps(obj, indent=2, default=str))


# ── helpers ──────────────────────────────────────────────────────────────────
def _diagnose(ctx: Ctx, inc: Incident) -> Plan:
    # A fault that is still open was already explained: do not pay a model again every pass.
    # (The stored plan is dropped when a resolved incident comes back.)
    known = (state.get(inc.id) or {}).get("plan") or {}
    asked = known.get("source") in ("llm", "skill+llm")
    plan = rca.diagnose(
        inc,
        ctx.registry,
        use_llm=ctx.cfg.use_llm and not asked,
        api_url=ctx.cfg.api_url,
        api_key=ctx.cfg.api_key,
        tenant=ctx.cfg.tenant_id,
    )
    if asked and not plan.action_spec and known["source"] == "llm":
        plan = Plan(**known)
    elif asked:
        plan.root_cause, plan.source = known.get("root_cause", plan.root_cause), "skill+llm"
    plan.remote_incident_id = plan.remote_incident_id or known.get("remote_incident_id", "")
    plan.log_diagnosis = known.get("log_diagnosis")
    # Tier-two: enrich opaque crashes with scrubbed-log analysis (no-op in --sim or
    # for structured infra faults). Notes are human status lines — suppress for --json.
    notes: list[str] = []
    if not plan.log_diagnosis:
        plan, notes = rca.enrich_with_logs(
            inc, plan, sim=ctx.sim, context=ctx.context or "",
            api_url=ctx.cfg.api_url, api_key=ctx.cfg.api_key, tenant=ctx.cfg.tenant_id,
            llm_base_url=ctx.cfg.llm_base_url, llm_model=ctx.cfg.llm_model,
            llm_key=ctx.cfg.llm_key,
        )
    if notes and not ctx.json_out:
        for note in notes:
            print(f"      {colors.dim(note)}")
    # Fleet: register the detected incident upstream (once) so the dashboard sees it and the
    # remediation outcome can be reported against it. The LLM path already has an id from
    # /diagnose; the offline path registers here via /incidents. Best-effort, never blocks.
    if ctx.uplink is not None and not plan.remote_incident_id:
        rid = ctx.uplink.report_incident(inc.to_dict(), plan.to_dict())
        if rid:
            plan.remote_incident_id = rid
    return plan


def _print_incident_line(inc: Incident, plan: Plan | None = None) -> None:
    dot = colors.severity(inc.severity, "●")
    head = f"  {dot} [{colors.severity(inc.severity)}] {inc.namespace}/{inc.name}"
    more = f" (+{inc.affected - 1} more pods)" if inc.affected > 1 else ""
    head += f"{colors.dim(more)}  {colors.dim(inc.reason)}  ({colors.dim(inc.id)})"
    print(head)
    if plan:
        gate = colors.risk(plan.risk, f"{plan.risk} risk")
        print(f"      → {colors.cyan(plan.action)}  ·  {gate}  ·  {plan.summary}")


def _print_plan(inc: Incident, plan: Plan) -> None:
    print(colors.bold(f"\n  {inc.reason} — {inc.namespace}/{inc.name}  ({inc.id})"))
    print(f"  {colors.dim('skill')}      {plan.skill}  ({plan.source})")
    print(f"  {colors.dim('risk')}       {colors.risk(plan.risk)}   "
          f"confidence {plan.confidence * 100:.0f}%   auto-eligible: {plan.auto}")
    print(f"  {colors.dim('summary')}    {plan.summary}")
    print(f"  {colors.dim('root cause')} {plan.root_cause}")
    if plan.log_diagnosis:
        ld = plan.log_diagnosis
        culprit = ld.get("culprit_process", "")
        confidence = ld.get("confidence", 0)
        print(f"  {colors.dim('log rca')}    {colors.magenta(str(ld.get('reason', '')))}  "
              f"{colors.dim(f'culprit {culprit} · {confidence}%')}")
    if plan.commands:
        print(f"  {colors.dim('remediation')}")
        for c in plan.commands:
            print(f"      {colors.green('$ ' + c)}")
    if plan.verify:
        print(f"  {colors.dim('verify')}")
        for c in plan.verify:
            print(f"      {colors.dim('$ ' + c)}")


def _open_incidents(ctx: Ctx) -> list[Incident]:
    return _scan(ctx)[0]


def _scan(ctx: Ctx) -> tuple[list[Incident], Any]:
    incidents, snap = cluster.scan(ctx.sim, ctx.namespace, ctx.context)
    state.sync(incidents, namespace=ctx.namespace, live=not ctx.sim, unread=snap.unread)
    return incidents, snap


def _select(ctx: Ctx, selector: str | None) -> list[Incident]:
    incidents = _open_incidents(ctx)
    if not selector:
        return incidents
    matches = [i for i in incidents if i.id.startswith(selector) or selector in i.name
               or i.reason.lower() == selector.lower()]
    return matches


# ── command handlers ─────────────────────────────────────────────────────────
def cmd_status(ctx: Ctx, args: argparse.Namespace) -> int:
    _, snap = _scan(ctx)
    open_now = [i for i in state.all_incidents() if i.get("status") != "resolved"]
    _report_snapshot(ctx, snap, open_incidents=len(open_now))

    if ctx.json_out:
        _emit_json({"snapshot": snap.to_dict(), "incidents": open_now})
        return 0

    mode = colors.dim("[sim]") if ctx.sim else colors.dim("[live]")
    print(colors.bold(f"🛰  KubePilot — Cluster Status  {mode}"))
    print(f"   Health:   {colors.health(snap.health_score)}  "
          f"({snap.pods_healthy}/{snap.pods_total} pods healthy)")
    print(f"   Cost:     ${snap.monthly_cost_usd:,.0f}/mo   "
          f"(${snap.monthly_waste_usd:,.0f} waste detected)")
    print(f"   Security: {snap.security_findings} "
          f"finding{'' if snap.security_findings == 1 else 's'}")
    resolved = sum(1 for i in state.all_incidents() if i.get("status") == "resolved")
    print(f"   Incidents: {len(state.all_incidents())} total · "
          f"{colors.yellow(str(len(open_now)))} open · {colors.green(str(resolved))} resolved")

    if not open_now:
        print(colors.green("\n   ✓ No active incidents — cluster healthy."))
        return 0
    print(colors.bold("\n   Active incidents:"))
    for rec in open_now[:15]:
        inc = Incident(**{k: v for k, v in rec.items() if k in Incident.__dataclass_fields__})
        plan = Plan(**rec["plan"]) if rec.get("plan") else None
        _print_incident_line(inc, plan)
    return 0


def cmd_scan(ctx: Ctx, args: argparse.Namespace) -> int:
    incidents = _open_incidents(ctx)
    if ctx.json_out:
        _emit_json([i.to_dict() for i in incidents])
        return 0
    if not incidents:
        print(colors.green("✓ Scan complete — no incidents detected."))
        return 0
    print(colors.bold(f"Detected {len(incidents)} incident(s):"))
    for inc in incidents:
        _print_incident_line(inc)
    print(colors.dim("\nNext: kubepilot plan   ·   kubepilot run --dry-run"))
    return 0


def cmd_diagnose(ctx: Ctx, args: argparse.Namespace) -> int:
    incidents = _select(ctx, args.incident)
    if not incidents:
        print(colors.yellow("No matching incidents."))
        return 0
    results = []
    for inc in incidents:
        plan = _diagnose(ctx, inc)
        state.upsert(inc, plan.to_dict())
        audit.record("diagnose", incident=inc.id, reason=inc.reason,
                     skill=plan.skill, risk=plan.risk, source=plan.source)
        results.append((inc, plan))
    if ctx.json_out:
        _emit_json([{"incident": i.to_dict(), "plan": p.to_dict()} for i, p in results])
        return 0
    for inc, plan in results:
        _print_plan(inc, plan)
    return 0


def cmd_plan(ctx: Ctx, args: argparse.Namespace) -> int:
    incidents = _select(ctx, args.incident)
    if not incidents:
        print(colors.yellow("No matching incidents."))
        return 0
    for inc in incidents:
        plan = _diagnose(ctx, inc)
        state.upsert(inc, plan.to_dict())
        if ctx.json_out:
            _emit_json({"incident": inc.to_dict(), "plan": plan.to_dict()})
        else:
            _print_plan(inc, plan)
            decision, why = _evaluate(ctx, inc, plan)
            tag = (colors.green("auto-apply (low risk)") if decision == AUTO
                   else colors.yellow(f"requires approval: {why}"))
            print(f"  {colors.dim('policy')}     {tag}")
    return 0


def _attempt_key(inc: Incident) -> str:
    return f"{inc.namespace}/{inc.owner_kind}/{inc.workload}"


def _evaluate(ctx: Ctx, inc: Incident, plan: Plan) -> tuple[str, str]:
    """The policy's verdict, given how often this workload was already changed automatically."""
    return ctx.policy.evaluate(plan, state.recent_attempts(_attempt_key(inc)))


def _remediate(ctx: Ctx, inc: Incident, plan: Plan, *, approved_by: str,
               dry_run: bool) -> Result:
    automatic = approved_by == "policy:auto" and not dry_run
    attempt = (state.reserve_attempt(_attempt_key(inc), ctx.policy.auto_max_attempts)
               if automatic else None)
    if automatic and not attempt:
        result = Result(DEFERRED, ["another run just used the last automatic attempt"])
    else:
        result = apply_plan(plan, sim=ctx.sim, dry_run=dry_run, context=ctx.context)
        if attempt and result.outcome in (DEFERRED, SATISFIED):
            state.release_attempt(_attempt_key(inc), attempt)
    for line in result.log:
        for row in line.splitlines():
            print(f"      {row}")
    if dry_run or result.outcome == DEFERRED:
        return result  # nothing happened, so there is nothing to record yet
    new_status = ("resolved" if result.ok
                  else "awaiting_approval" if result.outcome == INSPECTED else "failed")
    state.set_status(inc.id, new_status, **({"undo": result.undo} if result.undo else {}))
    audit.record("remediate", incident=inc.id, reason=inc.reason, skill=plan.skill,
                 action=plan.action, target=f"{inc.namespace}/{inc.owner_kind}/{inc.workload}",
                 risk=plan.risk, approved_by=approved_by,
                 result=result.outcome, commands=plan.commands)
    if result.outcome in (INSPECTED, SATISFIED):
        return result  # nothing changed: not an event for metrics, chat or the fleet view
    ok = result.ok
    # Fleet uplink: report the outcome when the control plane already tracks this incident
    # (the LLM /diagnose path returns an id). Best-effort; never blocks.
    if ctx.uplink is not None and plan.remote_incident_id:
        ctx.uplink.report_remediation(plan.remote_incident_id, action=plan.action,
                                      target=inc.target, ok=ok, detail=f"kubepilot:{approved_by}")
    # Integrations: a discrete event worth a metric + a ping.
    metrics.inc("kubepilot_remediations_total", outcome="applied" if ok else "failed",
                cluster=ctx.cfg.cluster_id or "local")
    if ctx.notifier is not None:
        ctx.notifier.notify(
            "remediation_applied" if ok else "remediation_failed",
            f"{'✓ applied' if ok else '✗ FAILED'}: {plan.action} on {inc.target} ({inc.reason})",
            incident=inc.id, risk=plan.risk, approved_by=approved_by)
    return result


def _outcome_line(result: Result, done: str) -> str:
    if result.outcome == DEFERRED:
        return colors.yellow("⏸ deferred to the next pass, nothing was changed")
    if result.outcome == INSPECTED:
        return colors.yellow("⏸ inspected only: this one needs a decision from you")
    if result.outcome == SATISFIED:
        return colors.green("✓ already in the desired state")
    return colors.green(f"✓ {done}") if result.ok else colors.red("✗ failed")


def cmd_fix(ctx: Ctx, args: argparse.Namespace) -> int:
    incidents = _select(ctx, args.incident)
    if not incidents:
        print(colors.yellow("No matching incidents."))
        return 0
    touched: set[tuple[str, str, str]] = set()
    failures = 0
    for inc in incidents:
        plan = _diagnose(ctx, inc)
        state.upsert(inc, plan.to_dict())
        _print_plan(inc, plan)
        decision, why = _evaluate(ctx, inc, plan)
        print(f"  {colors.dim('policy')}     {why}")
        workload = (inc.namespace, inc.owner_kind, inc.workload)
        if plan.action_spec and workload in touched:
            print(colors.yellow("\n  ⏸ skipped: this workload was already changed in this run. "
                                "Re-run to see whether it still needs this."))
            continue

        if args.dry_run:
            print(colors.dim("\n  -- dry run --"))
            _remediate(ctx, inc, plan, approved_by="dry-run", dry_run=True)
            continue

        # Hybrid write model: a fix that needs approval can become a PR instead of a
        # terminal prompt. --yes means "apply now", so it skips the PR path.
        if decision == APPROVE and not args.yes and _use_pr(ctx, getattr(args, "pr", None)):
            outcome, detail = _open_pr_for(ctx, inc, plan)
            if outcome in (gitops.OPENED, gitops.SIM):
                label = "PR (sim)" if outcome == gitops.SIM else "opened PR"
                print(colors.green(f"\n  ↳ {label}: {detail}"))
                continue
            print(colors.yellow(f"\n  PR path unavailable — {detail}"))
            # fall through to interactive / queued approval

        approved_by = "human"
        if decision == AUTO and args.auto:
            print(colors.green("\n  ✓ low-risk — auto-applying under policy"))
            approved_by = "policy:auto"
        elif args.yes:
            print(colors.cyan("\n  ✓ approved (--yes)"))
        elif not sys.stdin.isatty():
            print(colors.yellow("\n  ⏸ requires approval — re-run with --yes "
                                "(non-interactive shell)."))
            state.set_status(inc.id, "awaiting_approval")
            continue
        else:
            ans = input(colors.bold("\n  Apply this remediation? [y/N] ")).strip().lower()
            if ans not in ("y", "yes"):
                print(colors.dim("  skipped."))
                state.set_status(inc.id, "awaiting_approval")
                continue

        result = _remediate(ctx, inc, plan, approved_by=approved_by, dry_run=False)
        print("  " + _outcome_line(result, "remediated."))
        if plan.action_spec and result.outcome != DEFERRED:
            touched.add(workload)
        failures += result.outcome == "failed"
    return 1 if failures else 0


def _use_pr(ctx: Ctx, pr_flag: bool | None) -> bool:
    """Resolve whether the GitOps PR path is active this run.

    ``--no-pr`` disables it; ``--pr`` forces it (narrated in ``--sim``, attempted live);
    default follows config (a repo *and* a token are configured)."""
    if pr_flag is False:
        return False
    if pr_flag is True:
        return True
    return ctx.cfg.gitops_enabled()


def _install_sigterm() -> None:
    try:
        signal.signal(signal.SIGTERM, _on_sigterm)
    except (ValueError, OSError, AttributeError):
        pass  # not the main thread / unsupported platform — KeyboardInterrupt still works


def _open_pr_for(ctx: Ctx, inc: Incident, plan: Plan) -> tuple[str, str]:
    """Attempt the GitOps PR path; on success set status + audit. Returns (outcome, detail)."""
    outcome, detail = gitops.propose_fix(ctx.cfg, inc.to_dict(), plan.to_dict(),
                                         sim=ctx.sim or cfgmod.read_only())
    if outcome in (gitops.OPENED, gitops.SIM):
        state.set_status(inc.id, PR_OPENED)
        audit.record("pull_request", incident=inc.id, reason=inc.reason, skill=plan.skill,
                     action=plan.action, risk=plan.risk,
                     url=detail if outcome == gitops.OPENED else "", mode=outcome)
    if outcome == gitops.OPENED:
        metrics.inc("kubepilot_prs_opened_total", cluster=ctx.cfg.cluster_id or "local")
        if ctx.notifier is not None:
            ctx.notifier.notify("pr_opened",
                                f"opened PR: {plan.action} on {inc.target} ({inc.reason})",
                                incident=inc.id, url=detail, risk=plan.risk)
    return outcome, detail


def _route_to_approval(ctx: Ctx, inc: Incident, plan: Plan, use_pr: bool, why: str) -> str:
    """Handle an approval-class plan: open a PR if enabled, else queue. Returns a count key."""
    if use_pr:
        outcome, detail = _open_pr_for(ctx, inc, plan)
        if outcome in (gitops.OPENED, gitops.SIM):
            label = "PR (sim)" if outcome == gitops.SIM else "opened PR"
            print(colors.green(f"      ↳ {label}: {detail}"))
            return "pr"
        print(colors.yellow(f"      ⏸ awaiting approval — {why} ({detail})"))
    else:
        print(colors.yellow(f"      ⏸ awaiting human approval — {why}"))
    if (state.get(inc.id) or {}).get("status") != "awaiting_approval":  # once, not every pass
        audit.record("held", incident=inc.id, reason=inc.reason, skill=plan.skill,
                     action=plan.action, risk=plan.risk, why=why)
    state.set_status(inc.id, "awaiting_approval")
    return "awaiting"


def _loop_pass(ctx: Ctx, auto: bool, use_pr: bool) -> dict[str, int]:
    ctx.policy = RemediationPolicy.load()  # so the kill-switch works without a restart
    incidents, snap = _scan(ctx)
    counts = {"auto": 0, "failed": 0, "deferred": 0, "pr": 0, "awaiting": 0, "handled": 0}
    touched: set[tuple[str, str, str]] = set()
    for inc in incidents:
        try:
            rec = state.get(inc.id)
            if rec and rec.get("status") in _HANDLED:
                counts["handled"] += 1
                continue
            plan = _diagnose(ctx, inc)
            state.upsert(inc, plan.to_dict())
            decision, why = _evaluate(ctx, inc, plan)
            _print_incident_line(inc, plan)
            workload = (inc.namespace, inc.owner_kind, inc.workload)
            if decision == AUTO and auto and workload in touched:
                print(colors.yellow("      ⏸ deferred: one change per workload per pass"))
                counts["deferred"] += 1
            elif decision == AUTO and auto:
                print(colors.green("      ↳ auto-remediating (low risk, policy-approved)…"))
                result = _remediate(ctx, inc, plan, approved_by="policy:auto", dry_run=False)
                print("      " + _outcome_line(result, "healed"))
                if result.outcome == DEFERRED:
                    counts["deferred"] += 1
                else:
                    touched.add(workload)
                    counts["auto" if result.ok else "failed"] += 1
            elif decision == APPROVE:
                counts[_route_to_approval(ctx, inc, plan, use_pr, why)] += 1
            else:  # AUTO-eligible but running in preview mode (no --auto)
                print(colors.yellow("      ⏸ preview only (no --auto)"))
                state.set_status(inc.id, "awaiting_approval")
                counts["awaiting"] += 1
        except Exception as exc:  # a single bad incident must not kill the daemon
            print(colors.red(f"      ✗ error handling {inc.id}: {exc}"))
    open_now = sum(1 for i in incidents
                   if (state.get(i.id) or {}).get("status") != "resolved")
    _report_snapshot(ctx, snap, open_incidents=open_now)
    _update_metrics(ctx, snap, open_incidents=open_now)
    return counts


def _where(ctx: Ctx) -> str:
    return "simulated" if ctx.sim else (ctx.context or cfgmod.scope() or "default")


def cmd_loop(ctx: Ctx, args: argparse.Namespace) -> int:
    pr_flag = getattr(args, "pr", None)
    # A preview must not write anywhere, and a pull request is a write.
    use_pr = _use_pr(ctx, pr_flag) if args.auto or pr_flag else False
    _install_sigterm()
    # Serve Prometheus metrics for the life of the (persistent) loop — not one-shot / --sim.
    if not ctx.sim and not args.once and ctx.cfg.metrics_port:
        if metrics.start(ctx.cfg.metrics_port):
            print(colors.dim(f"  metrics on :{ctx.cfg.metrics_port}/metrics"))
    header = colors.bold("🛰  KubePilot autonomous loop")
    mode = "auto-remediate low-risk" if args.auto else "preview (read-only)"
    if use_pr:
        mode += " · PR medium/high"
    while True:
        print(f"\n{header}  ·  {colors.dim(mode)}  ·  {colors.dim('cluster: ' + _where(ctx))}")
        try:
            counts = _loop_pass(ctx, args.auto, use_pr)
        except cluster.ClusterError as exc:
            if args.once:
                raise
            # An API server blip is exactly when the loop must stay alive.
            print(colors.red(f"  cluster unreachable, retrying next pass: {exc}"))
            counts = {}
        names = {"auto": "auto-healed", "failed": "failed", "deferred": "deferred",
                 "pr": "PR'd", "awaiting": "awaiting approval", "handled": "already handled"}
        summary = ", ".join(f"{counts[k]} {name}" for k, name in names.items() if counts.get(k))
        if counts:
            print(colors.dim(f"\n  pass complete — {summary or 'nothing to do'}"))
        if counts.get("awaiting"):
            print(colors.dim("  approve with:  kubepilot fix <id> --yes"))
        if args.once or _STOP:
            if _STOP:
                print(colors.dim("\nreceived SIGTERM — stopping."))
            return 0
        try:
            for _ in range(max(1, args.interval)):
                if _STOP:
                    break
                time.sleep(1)
        except KeyboardInterrupt:
            print(colors.dim("\nstopped."))
            return 0


def cmd_run(ctx: Ctx, args: argparse.Namespace) -> int:
    """The friendly one-shot entrypoint: one autonomous pass, auto-applying low-risk
    fixes and opening PRs / queueing the rest. ``kubepilot run`` ≡ ``loop --auto --once``;
    with ``--dry-run`` it decides everything and changes nothing."""
    return cmd_loop(ctx, argparse.Namespace(auto=not args.dry_run, once=True, interval=args.interval,
                                            pr=getattr(args, "pr", None)))


def cmd_watch(ctx: Ctx, args: argparse.Namespace) -> int:
    print(colors.dim(f"Watching every {args.interval}s (Ctrl+C to stop)…"))
    try:
        while True:
            sys.stdout.write("\x1b[2J\x1b[H")
            cmd_status(ctx, args)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(colors.dim("\nstopped."))
        return 0


def cmd_incidents(ctx: Ctx, args: argparse.Namespace) -> int:
    records = state.all_incidents()[: args.limit]
    if ctx.json_out:
        _emit_json(records)
        return 0
    if not records:
        print(colors.green("No incidents recorded. Run: kubepilot scan"))
        return 0
    for rec in records:
        status = rec.get("status", "open")
        scolor = (colors.green if status == "resolved"
                  else colors.cyan if status == PR_OPENED
                  else colors.yellow if status == "awaiting_approval"
                  else colors.red)
        print(f"\n{colors.bold(rec.get('reason', '?'))} "
              f"[{colors.severity(rec.get('severity', 'medium'))}] "
              f"{rec.get('namespace')}/{rec.get('name')}  ({rec.get('id')})")
        print(f"   status: {scolor(status)}")
        plan = rec.get("plan")
        if plan:
            print(f"   fix:    {colors.cyan(plan.get('action', '?'))} "
                  f"({plan.get('risk')} risk) — {plan.get('summary', '')}")
    return 0


def cmd_skills(ctx: Ctx, args: argparse.Namespace) -> int:
    if args.skill_action == "show":
        skill = ctx.registry.get(args.name)
        if not skill:
            print(colors.red(f"No skill named '{args.name}'."))
            return 1
        if ctx.json_out:
            _emit_json({k: getattr(skill, k) for k in (
                "name", "title", "reasons", "severity", "risk", "auto",
                "summary", "action", "commands", "verify", "rollback", "references")})
            return 0
        print(colors.bold(f"\n{skill.title}"))
        print(f"  {colors.dim('name')}     {skill.name}")
        print(f"  {colors.dim('handles')}  {', '.join(skill.reasons)}")
        print(f"  {colors.dim('risk')}     {colors.risk(skill.risk)}   "
              f"auto: {skill.auto}   severity: {colors.severity(skill.severity)}")
        print(f"  {colors.dim('action')}   {skill.action}")
        print(f"\n{skill.body.strip()}")
        return 0

    # list
    if ctx.json_out:
        _emit_json([{"name": s.name, "reasons": s.reasons, "risk": s.risk,
                     "auto": s.auto, "severity": s.severity} for s in ctx.registry.skills])
        return 0
    if not len(ctx.registry):
        print(colors.yellow(f"No skills found in {ctx.registry and 'skills dir'}. "
                            "Set KUBEPILOT_SKILLS_DIR."))
        return 0
    print(colors.bold(f"KubePilot skills library ({len(ctx.registry)} skills)\n"))
    print(f"  {'SKILL':<24}{'RISK':<8}{'AUTO':<6}REASONS")
    for s in ctx.registry.skills:
        auto = colors.green("yes") if s.auto else colors.dim("no ")
        print(f"  {s.name:<24}{colors.risk(s.risk):<8}{auto:<6}{colors.dim(', '.join(s.reasons))}")
    print(colors.dim("\n  kubepilot skills show <name>   ·   add your own in ./skills/*.md"))
    return 0


def cmd_policy(ctx: Ctx, args: argparse.Namespace) -> int:
    pol = ctx.policy
    if args.policy_action == "set":
        try:
            key, value = args.kv.split("=", 1)
            pol.set_kv(key, value)
            pol.save()
        except (ValueError, OSError) as exc:
            print(colors.red(f"error: {exc}"))
            if (cfgmod.home_dir() / "policy.toml").is_symlink():
                print(colors.dim("In a cluster the policy lives in the ConfigMap: "
                                 "kubectl -n kubepilot-system edit configmap kubepilot-config"))
            return 1
        print(colors.green(f"policy updated: {args.kv}"))
    if ctx.json_out:
        _emit_json(vars(pol))
        return 0
    print(colors.bold("RemediationPolicy"))
    print(f"  auto_remediate        {pol.auto_remediate}")
    print(f"  auto_max_risk         {colors.risk(pol.auto_max_risk)}")
    print(f"  require_approval_all  {pol.require_approval_all}")
    print(f"  auto_max_memory       {pol.auto_max_memory}")
    print(f"  auto_max_attempts     {pol.auto_max_attempts}  {colors.dim('(per workload, 24h)')}")
    print(f"  protected_namespaces  {', '.join(pol.protected_namespaces)}")
    print(colors.dim("\n  Fixes at or below auto_max_risk auto-apply; everything else "
                     "waits for human approval."))
    print(colors.dim("  set:  kubepilot policy set auto_max_risk=medium"))
    return 0


def cmd_config(ctx: Ctx, args: argparse.Namespace) -> int:
    from . import config as cfgmod

    from .loganalysis.router import provider_name
    cfg = ctx.cfg
    if ctx.json_out:
        _emit_json({"api_url": cfg.api_url, "tenant_id": cfg.tenant_id, "model": cfg.model,
                    "use_llm": cfg.use_llm, "log_provider": provider_name(cfg.llm_configured()),
                    "llm_base_url": cfg.llm_base_url, "llm_model": cfg.llm_model,
                    "git_repo": cfg.git_repo, "pr_path": cfg.gitops_enabled(),
                    "cluster_id": cfg.cluster_id, "uplink": cfg.uplink_enabled(),
                    "integrations": cfg.integrations(),
                    "skills_dir": str(cfgmod.skills_dir()), "home": str(cfgmod.home_dir())})
        return 0
    print(colors.bold("KubePilot configuration"))
    print(f"  mode        {'LLM (control-plane)' if cfg.use_llm and cfg.api_url else 'offline (skills engine)'}")
    print(f"  api_url     {cfg.api_url or colors.dim('(unset — offline)')}")
    print(f"  tenant_id   {cfg.tenant_id}")
    print(f"  api_key     {cfg.redacted_key()}")
    print(f"  model       {cfg.model or colors.dim('(control-plane default)')}")
    print(f"  log-rca     {provider_name(cfg.llm_configured())}  "
          f"{colors.dim('(tier-two; opaque crashes only — deterministic by default)')}")
    print(f"  llm-url     {cfg.llm_base_url or colors.dim('(unset — AI off)')}")
    print(f"  llm-model   {cfg.llm_model or colors.dim('(unset)')}")
    print(f"  llm-key     {cfg.redacted_llm_key()}")
    print(f"  git-repo    {cfg.git_repo or colors.dim('(unset — PR path off)')}")
    print(f"  git-token   {cfg.redacted_token()}")
    print(f"  pr-path     {colors.green('on') if cfg.gitops_enabled() else colors.dim('off')}  "
          f"{colors.dim('(medium/high-risk fixes open a PR)')}")
    print(f"  cluster-id  {cfg.cluster_id or colors.dim('(unset — fleet uplink off)')}")
    print(f"  uplink      {colors.green('on') if cfg.uplink_enabled() else colors.dim('off')}  "
          f"{colors.dim('(reports snapshots to the control plane)')}")
    ints = cfg.integrations()
    print(f"  integrate   {colors.green(', '.join(ints)) if ints else colors.dim('none (fully local)')}  "
          f"{colors.dim('(Prometheus /metrics · Slack/webhook events)')}")
    print(f"  skills_dir  {cfgmod.skills_dir()}")
    print(f"  home        {cfgmod.home_dir()}")
    return 0


def cmd_audit(ctx: Ctx, args: argparse.Namespace) -> int:
    if args.verify:
        count, broken = audit.verify()
        if ctx.json_out:
            _emit_json({"entries": count, "broken_at": broken})
        elif broken:
            print(colors.red(f"✗ audit chain broken at line {broken} of {count}: that entry, or "
                             "the one before it, was changed after it was written, or predates "
                             "the chain."))
        else:
            print(colors.green(f"✓ audit chain intact ({count} entries)."))
        return 1 if broken else 0
    entries = audit.tail(args.limit)
    if ctx.json_out:
        _emit_json(entries)
        return 0
    if not entries:
        print(colors.green("Audit trail is empty — actions are recorded as KubePilot acts."))
        return 0
    print(colors.bold(f"Audit trail — last {len(entries)} event(s)  "
                      f"{colors.dim(str(audit.path()))}"))
    for e in entries:
        ts = e.get("ts", "")[:19].replace("T", " ")
        event = e.get("event", "?")
        ecolor = {"remediate": colors.green, "rollback": colors.yellow,
                  "diagnose": colors.cyan}.get(event, lambda s: s)
        if event == "diagnose":
            detail = f"{e.get('reason', '')} → skill:{e.get('skill', '')} ({e.get('source', '')})"
        elif event == "remediate":
            detail = (f"{e.get('action', '')} [{e.get('risk', '')}] "
                      f"by {e.get('approved_by', '')} → {e.get('result', '')}")
        elif event == "rollback":
            detail = f"{e.get('action', '')} reverted by {e.get('approved_by', '')} → {e.get('result', '')}"
        elif event == "held":
            detail = f"{e.get('action', '')} [{e.get('risk', '')}] {e.get('why', '')}"
        else:
            detail = ""
        print(f"  {colors.dim(ts)}  {ecolor(event.upper().ljust(10))}  "
              f"{colors.dim((e.get('incident', '') or '').ljust(10))}  {detail}")
    return 0


def cmd_rollback(ctx: Ctx, args: argparse.Namespace) -> int:
    rec = state.find(args.incident)
    if not rec:
        print(colors.red(f"No incident matching '{args.incident}'. Run: kubepilot incidents"))
        return 1
    plan_d = rec.get("plan")
    if not plan_d:
        print(colors.yellow("That incident has no remediation plan yet. Run: kubepilot diagnose"))
        return 1
    plan = Plan(**plan_d)
    undo = rec.get("undo") or []
    if not undo:
        print(colors.yellow("Nothing to roll back: KubePilot has not changed this workload, or "
                            "that change was already rolled back or cannot be undone this way."))
        return 1

    target = f"{rec.get('namespace')}/{rec.get('name')}"
    print(colors.bold(f"\n  Rollback — {plan.skill} on {target}  ({rec.get('id')})"))
    for c in undo:
        print(f"      {colors.yellow('$ ' + c)}")
    # Rollback runs the recorded undo *command strings* (vetted as kubectl-only),
    # so clear the structured action_spec or apply() would re-run the original fix.
    rb = replace(plan, commands=undo, verify=[], rollback=[], action_spec=None, unsafe=False, hold="")

    if args.dry_run:
        for line in apply_plan(rb, sim=ctx.sim, dry_run=True, context=ctx.context).log:
            print(f"      {line}")
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            print(colors.yellow("\n  rollback requires --yes in a non-interactive shell."))
            return 1
        if input(colors.bold("\n  Execute rollback? [y/N] ")).strip().lower() not in ("y", "yes"):
            print(colors.dim("  cancelled."))
            return 0

    result = apply_plan(rb, sim=ctx.sim, dry_run=False, context=ctx.context)
    ok = result.ok
    for line in result.log:
        print(f"      {line}")
    changed = ok or result.changed
    if changed:  # one change, one rollback: a second one would undo something else
        state.set_status(rec["id"], "open", undo=[])
    audit.record("rollback", incident=rec["id"], reason=rec.get("reason"), skill=plan.skill,
                 action=plan.action, approved_by="human", result="ok" if ok else "unhealthy" if changed else "failed",
                 commands=undo)
    if ok:
        print(colors.green("  ✓ rolled back."))
    elif changed:  # normal when the fix is what made it healthy
        print(colors.yellow("  ✓ rolled back, and the workload is not healthy in that state."))
    else:
        print(colors.red("  ✗ rollback failed."))
    return 0 if changed else 1


def cmd_init(ctx: Ctx, args: argparse.Namespace) -> int:
    home = cfgmod.home_dir()
    cfg_path, pol_path = home / "config.toml", home / "policy.toml"
    created: list = []
    if not cfg_path.exists() or args.force:
        cfg_path.write_text(_CONFIG_TEMPLATE, encoding="utf-8")
        created.append(cfg_path)
    if not pol_path.exists() or args.force:
        RemediationPolicy().save()
        created.append(pol_path)
    print(colors.bold("KubePilot initialised."))
    print(f"  home        {home}")
    print(f"  config      {cfg_path}  {colors.green('(created)') if cfg_path in created else colors.dim('(exists)')}")
    print(f"  policy      {pol_path}  {colors.green('(created)') if pol_path in created else colors.dim('(exists)')}")
    print(f"  skills      {cfgmod.skills_dir()}")
    print(colors.dim("\n  Point config.toml at a control plane for GPT-powered RCA, or stay "
                     "offline.\n  Try:  kubepilot demo"))
    return 0


def cmd_check(ctx: Ctx, args: argparse.Namespace) -> int:
    """CI gate — exit non-zero when incidents at/above --fail-on are present."""
    incidents, snap = cluster.scan(ctx.sim, ctx.namespace, ctx.context)
    threshold = _SEV_RANK.get(args.fail_on, 3)
    failing = [i for i in incidents if _SEV_RANK.get(i.severity, 2) >= threshold]
    if ctx.json_out:
        _emit_json({"total": len(incidents), "fail_on": args.fail_on, "failing": len(failing),
                    "health": snap.health_score, "incidents": [i.to_dict() for i in failing]})
        return 1 if failing else 0
    if not incidents:
        print(colors.green("✓ check passed — no incidents detected."))
        return 0
    print(f"Detected {len(incidents)} incident(s); {len(failing)} at or above "
          f"'{args.fail_on}' (health {snap.health_score:.0f}%).")
    for i in failing:
        _print_incident_line(i)
    if failing:
        print(colors.red(f"\n✗ check failed — {len(failing)} incident(s) >= {args.fail_on}."))
        return 1
    print(colors.green(f"\n✓ check passed — nothing >= {args.fail_on}."))
    return 0


def cmd_demo(ctx: Ctx, args: argparse.Namespace) -> int:
    ctx.sim = True
    ctx.uplink = ctx.notifier = None
    cfgmod.set_scope("sim", simulated=True)  # a demo resets only the simulator's own state and audit trail
    state.clear()
    audit.clear()
    print(colors.bold("━━━ KubePilot demo (simulated cluster, no creds needed) ━━━\n"))
    print(colors.dim("1) A cluster with several broken workloads:\n"))
    cmd_status(ctx, args)
    time.sleep(0.4)
    print(colors.dim("\n2) Running the autonomous loop — low-risk fixes auto-heal, "
                     "risky ones wait for you:\n"))
    loop_args = argparse.Namespace(auto=True, once=True, interval=5)
    cmd_loop(ctx, loop_args)
    time.sleep(0.4)
    print(colors.dim("\n3) Final state — engineers only had to approve the risky few:\n"))
    cmd_status(ctx, args)
    print(colors.dim("\n   Audit trail:  kubepilot audit --sim   ·   "
                     "approve one:  kubepilot fix <id> --sim --yes"))
    return 0


# ── argv parsing ─────────────────────────────────────────────────────────────
def _extract_globals(argv: list[str]) -> tuple[dict[str, Any], list[str]]:
    g: dict[str, Any] = {"sim": False, "json": False, "namespace": None, "context": None}
    rest: list[str] = []
    it = iter(argv)
    for a in it:
        if a == "--sim":
            g["sim"] = True
        elif a == "--json":
            g["json"] = True
        elif a in ("-n", "--namespace"):
            g["namespace"] = next(it, None)
        elif a.startswith("--namespace="):
            g["namespace"] = a.split("=", 1)[1]
        elif a == "--context":
            g["context"] = next(it, None)
        elif a.startswith("--context="):
            g["context"] = a.split("=", 1)[1]
        else:
            rest.append(a)
    return g, rest


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="kubepilot",
        description="Finds broken Kubernetes workloads, applies small bounded fixes, "
                    "and asks you about the rest.",
        epilog="Global flags (any position): --sim  -n/--namespace NS  --context CTX  --json",
    )
    p.add_argument("--version", action="version", version=f"kubepilot {__version__}")
    sub = p.add_subparsers(dest="command", metavar="<command>")

    sub.add_parser("status", help="cluster health, cost, security, open incidents")
    sub.add_parser("scan", help="run one detection pass")

    d = sub.add_parser("diagnose", help="root cause and proposed fix for incidents")
    d.add_argument("incident", nargs="?", help="incident id/name (default: all)")

    pl = sub.add_parser("plan", help="show the remediation plan without applying")
    pl.add_argument("incident", nargs="?", help="incident id/name (default: all)")

    f = sub.add_parser("fix", help="approve & execute a remediation")
    f.add_argument("incident", nargs="?", help="incident id/name (default: all)")
    f.add_argument("--auto", action="store_true", help="auto-apply if policy allows (low risk)")
    f.add_argument("--yes", action="store_true", help="skip the approval prompt")
    f.add_argument("--dry-run", action="store_true", help="show commands; change nothing")
    f.add_argument("--pr", action=argparse.BooleanOptionalAction, default=None,
                   help="open a GitOps PR instead of prompting (default: follow config)")

    lp = sub.add_parser("loop", help="autonomous loop: detect→diagnose→plan→(auto|approve)→verify")
    lp.add_argument("--auto", action="store_true", help="auto-apply low-risk fixes")
    lp.add_argument("--once", action="store_true", help="single pass then exit")
    lp.add_argument("--interval", type=int, default=15, help="seconds between passes (default 15)")
    lp.add_argument("--pr", action=argparse.BooleanOptionalAction, default=None,
                    help="open a PR for medium/high-risk fixes (default: follow config)")

    rn = sub.add_parser("run", help="one autonomous pass (auto-apply low-risk) — the quickstart")
    rn.add_argument("--dry-run", action="store_true", help="show decisions; change nothing")
    rn.add_argument("--interval", type=int, default=15, help=argparse.SUPPRESS)
    rn.add_argument("--pr", action=argparse.BooleanOptionalAction, default=None,
                    help="open a PR for medium/high-risk fixes (default: follow config)")

    w = sub.add_parser("watch", help="live terminal dashboard")
    w.add_argument("--interval", type=int, default=5, help="refresh seconds (default 5)")

    inc = sub.add_parser("incidents", help="list recent incidents + remediations")
    inc.add_argument("--limit", type=int, default=20)

    au = sub.add_parser("audit", help="view the remediation audit trail")
    au.add_argument("--limit", type=int, default=20)
    au.add_argument("--verify", action="store_true", help="check the hash chain for tampering")

    rb = sub.add_parser("rollback", help="revert a remediation via its skill's rollback steps")
    rb.add_argument("incident", help="incident id/name")
    rb.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    rb.add_argument("--dry-run", action="store_true", help="show rollback commands; change nothing")

    ini = sub.add_parser("init", help="scaffold ~/.kubepilot config + policy")
    ini.add_argument("--force", action="store_true", help="overwrite existing files")

    ck = sub.add_parser("check", help="CI gate: exit non-zero on incidents at/above --fail-on")
    ck.add_argument("--fail-on", choices=["low", "medium", "high", "critical"], default="high")

    sk = sub.add_parser("skills", help="browse the remediation skills library")
    sksub = sk.add_subparsers(dest="skill_action")
    sksub.add_parser("list", help="list all skills")
    sksh = sksub.add_parser("show", help="show one skill")
    sksh.add_argument("name", help="skill name")

    po = sub.add_parser("policy", help="view/edit the RemediationPolicy")
    posub = po.add_subparsers(dest="policy_action")
    posub.add_parser("show", help="show current policy")
    post = posub.add_parser("set", help="set KEY=VALUE")
    post.add_argument("kv", metavar="KEY=VALUE")

    sub.add_parser("config", help="show configuration")
    sub.add_parser("demo", help="scripted end-to-end demo (no cluster needed)")
    return p


_HANDLERS = {
    "status": cmd_status, "scan": cmd_scan, "diagnose": cmd_diagnose, "plan": cmd_plan,
    "fix": cmd_fix, "loop": cmd_loop, "run": cmd_run, "watch": cmd_watch,
    "incidents": cmd_incidents, "audit": cmd_audit, "rollback": cmd_rollback,
    "init": cmd_init, "check": cmd_check, "skills": cmd_skills, "policy": cmd_policy,
    "config": cmd_config, "demo": cmd_demo,
}


_OFFLINE = {"skills", "policy", "config", "init", "demo"}


def _load_config(globals_: dict[str, Any]) -> Config:
    cfg = Config.load()
    if globals_["namespace"] is None and not globals_["sim"]:
        globals_["namespace"] = os.environ.get("KUBEPILOT_NAMESPACE") or None
    return cfg


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to cp1252; make Unicode output safe everywhere.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass

    argv = list(sys.argv[1:] if argv is None else argv)
    globals_, rest = _extract_globals(argv)
    parser = build_parser()
    args = parser.parse_args(rest)

    if not args.command:
        parser.print_help()
        return 0

    # default sub-actions
    if args.command == "skills" and not getattr(args, "skill_action", None):
        args.skill_action = "list"
    if args.command == "policy" and not getattr(args, "policy_action", None):
        args.policy_action = "show"

    if globals_["sim"]:
        cfgmod.set_scope("sim", simulated=True)
    elif args.command in _OFFLINE:
        cfgmod.set_scope("")
    else:
        cfgmod.set_scope(globals_["context"] or cluster.current_context())

    dry_run = bool(getattr(args, "dry_run", False))
    state.begin(read_only=dry_run)

    cfg = _load_config(globals_)
    ctx = Ctx(
        sim=globals_["sim"],
        json_out=globals_["json"],
        namespace=globals_["namespace"],
        context=globals_["context"],
        cfg=cfg,
        registry=SkillRegistry.load(),
        policy=RemediationPolicy.load(),
    )
    # Integrations: only outside --sim (a demo must not phone home or fire webhooks).
    # A dry run tells nobody either.
    ctx.uplink = None if ctx.sim or dry_run else uplink.from_config(ctx.cfg)
    ctx.notifier = None if ctx.sim or dry_run else notify.from_config(ctx.cfg)
    if ctx.json_out:
        colors.set_enabled(False)

    try:
        return _HANDLERS[args.command](ctx, args)
    except cluster.ClusterError as exc:
        print(colors.red(f"cluster error: {exc}"), file=sys.stderr)
        print(colors.dim("tip: run with --sim to use the bundled demo cluster."), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
