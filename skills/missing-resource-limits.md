---
name: missing-resource-limits
title: "MissingLimits — container has no memory limit"
reasons: [MissingLimits]
severity: low
risk: low
auto: true
summary: "Set requests and a memory limit sized from observed usage. Waits for a human if there is no usage data."
action: set-default-limits
verb: set_resources
target: Deployment
requests: [cpu={cpu_request}, memory={memory_request}]
limits: [memory={memory_limit}]
verify:
  - kubectl -n {namespace} rollout status {resource} --timeout=120s
  - kubectl -n {namespace} get {resource}
rollback:
  - kubectl -n {namespace} rollout undo {resource}
references:
  - https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/
  - https://kubernetes.io/docs/tasks/administer-cluster/manage-resources/quota-memory-cpu-namespace/
---

## Symptoms
The workload's containers declare no `resources.requests` or `resources.limits`. Pods land in the `BestEffort` QoS class, are first to be evicted under node pressure, and can starve neighbours of CPU/memory because the scheduler treats their request as zero.

## Root cause
The manifest simply omits the `resources` block. Without requests the scheduler cannot bin-pack accurately (it assumes the pod needs nothing), and without limits a single container can consume an entire node. This is a configuration-hygiene gap rather than a runtime failure.

## Diagnosis
- `kubectl -n {namespace} get pod {pod} -o jsonpath='{.status.qosClass}'` returns `BestEffort` when nothing is set.
- `kubectl -n {namespace} describe pod {pod}` shows empty `Requests`/`Limits`.
- Sample real usage with `kubectl top pod {pod}` to pick defaults that reflect actual consumption.

## Remediation
KubePilot classifies this as LOW risk, but only applies it automatically when metrics-server can tell it what the container really uses. The memory limit is at least twice the observed usage (minimum 512Mi), the request covers current usage (minimum 128Mi), and nothing the owner already set is lowered. Without usage data a limit would be a guess that could kill a healthy app, so the fix waits for a human. No CPU limit is set, because throttling is not a repair. One sample is not a peak: re-tune after a few days of data.

## Prevention
Enforce a `LimitRange` per namespace to inject defaults automatically, add a policy (e.g. Kyverno/Gatekeeper) that rejects pods without resources, and bake requests/limits into Helm chart values so new workloads ship with them from day one.
