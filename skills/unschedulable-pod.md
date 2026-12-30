---
name: unschedulable-pod
title: "Unschedulable — pod stuck Pending, scheduler cannot place it"
reasons: [Unschedulable]
severity: medium
risk: high
auto: false
summary: "Show what the scheduler is missing. Adding nodes or cutting requests is a capacity decision."
action: inspect-scheduling
commands:
  - kubectl -n {namespace} describe pod {pod}
  - kubectl get nodes
verify:
  - kubectl -n {namespace} get pod {pod} -o wide
  - kubectl -n {namespace} rollout status {resource} --timeout=180s
rollback:
  - kubectl -n {namespace} rollout undo {resource}
references:
  - https://kubernetes.io/docs/concepts/scheduling-eviction/
  - https://kubernetes.io/docs/concepts/scheduling-eviction/taint-and-toleration/
---

## Symptoms
The pod stays `Pending` indefinitely and `kubectl describe` shows a `FailedScheduling` event such as `0/N nodes are available: insufficient cpu`, `insufficient memory`, `had taint {…} that the pod didn't tolerate`, `node(s) didn't match node affinity`, or `had volume node affinity conflict`.

## Root cause
No node satisfies the pod's constraints. The constraint can be capacity (requests exceed any node's allocatable headroom), taints the pod has no toleration for, node affinity / nodeSelector that matches no node, anti-affinity spreading rules, topology spread constraints, or a PersistentVolume pinned to a zone with no schedulable node. The pod is correct; the cluster cannot currently accommodate it.

## Diagnosis
- `kubectl -n {namespace} describe pod {pod}` — the `Events` line enumerates exactly why each node was rejected.
- `kubectl describe nodes` (or `kubectl top nodes`) to see allocatable vs requested capacity.
- Inspect the pod's `nodeSelector`, `affinity`, `tolerations`, and resource `requests` to see which constraint is binding.

## Remediation
KubePilot shows what the scheduler is missing and changes nothing: cutting the request of a job that needs 32Gi only moves the failure. Depending on the message, add nodes or let the cluster autoscaler do it, lower a request that is known to be inflated, add a matching toleration, or relax an over-strict affinity rule.

## Prevention
Right-size requests against real usage so pods fit, run the cluster autoscaler with sensible min/max, keep taints/affinity rules intentional and documented, and alert on pods Pending beyond a threshold so capacity gaps surface before they block a deploy.
