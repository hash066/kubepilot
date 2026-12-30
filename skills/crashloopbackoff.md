---
name: crashloopbackoff
title: "CrashLoopBackOff — container keeps crashing on start"
reasons: [CrashLoopBackOff]
severity: critical
risk: medium
auto: false
summary: "Roll back to the previous revision, after a human has read the crash logs."
action: rollback-to-previous
verb: rollout_undo
target: Deployment
to_revision: "{previous_revision}"
verify:
  - kubectl -n {namespace} rollout status {resource} --timeout=180s
  - kubectl -n {namespace} get {resource}
rollback:
  - kubectl -n {namespace} rollout undo {resource}
references:
  - https://kubernetes.io/docs/tasks/debug/debug-application/debug-running-pod/
  - https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/
---

## Symptoms
Pods cycle through `Running` and `CrashLoopBackOff`, the restart count climbs steadily, and kubelet applies an exponential back-off (capped at 5 minutes) between restart attempts. The workload never reaches a stable Ready state.

## Root cause
The container's main process exits soon after start. Common causes are an application bug or unhandled exception on boot, a missing or malformed config/env var, a failed dependency (database, downstream service), a bad entrypoint/command, or a non-zero exit from a liveness-driven kill. Because it can be a genuine code defect, a blind restart often will not fix it.

## Diagnosis
- `kubectl -n {namespace} logs {pod} --previous` shows the output of the crashed instance — the most important signal.
- `kubectl -n {namespace} describe pod {pod}` reveals the last exit code (1 = app error, 137 = OOM/SIGKILL, 139 = segfault) and recent events.
- Confirm whether the crash started after a recent image or config change with `kubectl -n {namespace} rollout history deployment/{workload}`.

## Remediation
KubePilot classifies this as MEDIUM risk and requires approval. Read the previous container logs first. If the crash started with a recent rollout, approve the rollback: it names the exact revision, so approving it twice cannot bring the broken one back. If this is the first revision, there is nothing to roll back to and KubePilot says so. If the crash survives a rollback, the new image is probably not the only cause: look at config, dependencies, data and the node, and remember that the earlier revision may have the same bug.

## Prevention
Add startup/readiness probes so bad revisions fail their rollout instead of taking traffic, gate deploys behind a canary, validate config at build time, and ensure the app exits non-zero only on truly fatal conditions so kubelet back-off semantics stay meaningful.
