---
name: overprovisioned
title: "OverProvisioned — workload reserves far more than it uses"
reasons: [OverProvisioned]
severity: low
risk: medium
auto: false
summary: "Rightsize requests and limits downward toward observed P95 usage to reclaim wasted capacity."
action: rightsize-down
commands:
  - kubectl -n {namespace} top pods
  - kubectl -n {namespace} describe {resource}
# For the person who does the resize: KubePilot shows these and does not run them.
verify:
  - kubectl -n {namespace} rollout status {resource} --timeout=120s
  - kubectl -n {namespace} top pods
rollback:
  - kubectl -n {namespace} rollout undo {resource}
references:
  - https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/
  - https://kubernetes.io/docs/tasks/run-application/vertical-pod-autoscaler/
---

## Symptoms
The workload's CPU and/or memory requests are many times its actual usage. `kubectl top` shows utilization well below the request, nodes report high reservation but low real load, and the cluster autoscaler keeps nodes warm to satisfy reservations that are never used — driving up cost.

## Root cause
Requests were set conservatively (copied from another service, padded "just in case", or sized for a peak that never materialized). Because the scheduler reserves capacity based on requests, over-large requests fragment nodes and force the cluster to run more (or larger) nodes than the real workload demands.

## Diagnosis
- Compare request vs usage: `kubectl -n {namespace} top pods -l app={workload}` against the configured `resources.requests`.
- Look at a few days of P95/P99 from your metrics stack, not a single snapshot, before cutting.
- Confirm headroom: leave margin above P95 so the rightsize does not cause throttling or OOM.

## Remediation
KubePilot does not detect or fix this automatically: there is no detector for it yet, and shrinking a workload from one usage sample can cause the very OOM kills it is meant to prevent. Use this as a runbook. Lower requests toward P95 usage over at least a week plus a safety margin, in small steps, and re-measure after each one.

## Prevention
Run the Vertical Pod Autoscaler in recommendation mode to surface right-sized values, review requests against usage on a regular cadence, and treat requests as a budget that must be justified by real telemetry rather than guesswork.
