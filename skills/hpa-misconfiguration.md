---
name: hpa-misconfiguration
title: "HPAMisconfigured — HorizontalPodAutoscaler cannot scale the workload"
reasons: [HPAMisconfigured]
severity: medium
risk: medium
auto: false
summary: "Add the resource request the autoscaler needs to compute utilization."
action: add-missing-request
verb: set_resources
target: Deployment
requests: [cpu={cpu_request}]
verify:
  - kubectl -n {namespace} rollout status {resource} --timeout=120s
  - kubectl -n {namespace} get hpa {name}
rollback:
  - kubectl -n {namespace} rollout undo {resource}
references:
  - https://kubernetes.io/docs/tasks/run-application/horizontal-pod-autoscale/
  - https://kubernetes.io/docs/tasks/run-application/horizontal-pod-autoscale-walkthrough/
---

## Symptoms
The HPA shows `<unknown>/<target>` for the current metric, `ScalingActive: False`, or it never adjusts replica count under load. Events may read `failed to get cpu utilization: missing request for cpu`, `unable to fetch metrics from resource metrics API`, or the HPA is pinned because `minReplicas == maxReplicas`.

## Root cause
The autoscaler cannot compute or act on a desired replica count. Common faults: the metrics-server (or custom-metrics adapter) is not installed/healthy so no metrics arrive; the target containers have no CPU/memory `requests`, so utilization-percentage targets are undefined; `minReplicas > maxReplicas` or they are equal; or the target utilization is set so low/high that it thrashes or never triggers.

## Diagnosis
- `kubectl -n {namespace} describe hpa {workload}` — the `Conditions` and `Events` state exactly why scaling is inactive.
- `kubectl top pods -n {namespace}` — if this fails cluster-wide, metrics-server is the problem, not the HPA.
- Confirm the scale-target's containers declare resource `requests`, and sanity-check `minReplicas`/`maxReplicas`/target.

## Remediation
KubePilot classifies this as MEDIUM risk and requires approval. It proposes a fix only for the one mechanical cause: the autoscaler reports `missing request for cpu` and names the container, so KubePilot adds that request to the target workload. Every other cause needs a person: metrics-server that is missing or unhealthy, a scale target that does not exist, or a utilization target that does not suit the app. Re-check that the HPA reports a real ratio and `ScalingActive: True`.

## Prevention
Install and monitor metrics-server (or your custom-metrics pipeline) as a cluster prerequisite, require resource requests on any HPA target via policy, validate HPA specs in CI (min < max, target in range), and alert on `ScalingActive: False` so a silently broken autoscaler is caught before a load spike.
