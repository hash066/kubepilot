---
name: probe-failure
title: "ProbeFailure — readiness or liveness probe failing"
reasons: [ProbeFailure]
severity: medium
risk: medium
auto: false
summary: "Show why the probe fails. The right path, port or timing is specific to the app."
action: inspect-probe
commands:
  - kubectl -n {namespace} describe pod {pod}
  - kubectl -n {namespace} logs {pod} -c {container} --tail=50
verify:
  - kubectl -n {namespace} rollout status {resource} --timeout=120s
  - kubectl -n {namespace} get {resource}
rollback:
  - kubectl -n {namespace} rollout undo {resource}
references:
  - https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/
  - https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/#container-probes
---

## Symptoms
Events show `Readiness probe failed` or `Liveness probe failed` with HTTP 404/connection-refused or timeouts. Readiness failures keep pods out of the Service endpoints (no traffic, looks like an outage); liveness failures restart the container and can manufacture a crash loop on an otherwise-healthy process.

## Root cause
The probe is misconfigured rather than the app being broken: a wrong `path` (endpoint moved or doesn't exist), wrong `port` (probing the wrong container port), or timing that is too aggressive — `initialDelaySeconds` shorter than the app's real startup, or `timeoutSeconds`/`failureThreshold` too tight for a service that occasionally takes longer to answer.

## Diagnosis
- `kubectl -n {namespace} describe pod {pod}` shows which probe failed and the exact error (404 vs timeout vs refused).
- `kubectl -n {namespace} exec {pod} -c {container} -- wget -qO- localhost:PORT/PATH` (or curl) to confirm the endpoint actually responds and on which port.
- Check whether failures happen only at startup (use a `startupProbe`) versus steady-state (timing or endpoint problem).

## Remediation
KubePilot shows the events and logs and changes nothing: the right path, port and timing are specific to the app, and loosening a liveness probe can hide a process that is really hung. Point the probe at the correct path and port, add a `startupProbe` for slow boots, and give `failureThreshold` and `timeoutSeconds` some margin.

## Prevention
Keep a dedicated lightweight `/healthz` (liveness) and `/ready` (readiness) endpoint, use `startupProbe` for slow-starting apps so liveness doesn't fire early, and load-test probe latency so thresholds reflect P99 response time, not the happy path.
