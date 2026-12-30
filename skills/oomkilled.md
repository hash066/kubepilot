---
name: oomkilled
title: "OOMKilled — container exceeded its memory limit"
reasons: [OOMKilled]
severity: high
risk: low
auto: true
summary: "Raise the memory limit of the container that was killed by 50%, up to the policy ceiling."
action: bump-memory-limit
verb: set_resources
target: Deployment
limits: [memory={new_limit}]
verify:
  - kubectl -n {namespace} rollout status {resource} --timeout=120s
  - kubectl -n {namespace} get {resource}
rollback:
  - kubectl -n {namespace} rollout undo {resource}
references:
  - https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/
  - https://kubernetes.io/docs/tasks/configure-pod-container/assign-memory-resource/
---

## Symptoms
The container's last terminated state shows `reason: OOMKilled` and exit code 137. Pods restart repeatedly and may enter CrashLoopBackOff if the limit is never raised.

## Root cause
The container's resident working set exceeded its `resources.limits.memory`, so the kernel cgroup OOM-killer terminated it. This is a capacity/config problem, not necessarily an application bug — though a genuine memory leak presents the same way and must be ruled out.

## Diagnosis
- `kubectl -n {namespace} describe pod {pod}` and look for `Last State: Terminated … Reason: OOMKilled`.
- Compare actual usage (`kubectl top pod {pod}`) against the configured limit.
- Check whether usage grows unbounded over time (leak) vs. a steady level just above the limit (under-provisioned).

## Remediation
KubePilot raises the limit of the container that was killed by 50% and leaves the other containers and the request alone. It classifies this as LOW risk and may apply it automatically, inside two bounds from the policy: the new limit must stay under `auto_max_memory` (4Gi by default), and after `auto_max_attempts` tries in 24 hours (3 by default) it stops and asks, because memory that keeps growing is a leak and not a sizing problem. If the container has no memory limit, the node itself ran out of memory and a human has to decide.

## Prevention
Set requests/limits from observed P95 usage, add a memory-based HPA or VPA where appropriate, and alert on `container_memory_working_set_bytes / limit > 0.85` before the kill happens.
