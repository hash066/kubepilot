---
name: config-error
title: "CreateContainerConfigError — missing or wrong ConfigMap/Secret reference"
reasons: [CreateContainerConfigError]
severity: high
risk: medium
auto: false
summary: "Create or correct the referenced ConfigMap/Secret (or fix the reference) so the container can be created."
action: find-missing-config
commands:
  - kubectl -n {namespace} get configmap,secret
  - kubectl -n {namespace} describe pod {pod}
verify:
  - kubectl -n {namespace} rollout status {resource} --timeout=120s
  - kubectl -n {namespace} get {resource}
rollback:
  - kubectl -n {namespace} rollout undo {resource}
references:
  - https://kubernetes.io/docs/concepts/configuration/configmap/
  - https://kubernetes.io/docs/concepts/configuration/secret/
---

## Symptoms
Pods are stuck in `CreateContainerConfigError` (or `CreateContainerError`) and never start. `describe pod` shows `configmap "…" not found`, `secret "…" not found`, or `couldn't find key … in ConfigMap/Secret`. Restart count stays at 0 because the container is never created.

## Root cause
The pod spec references a ConfigMap or Secret — via `envFrom`, `valueFrom.configMapKeyRef`/`secretKeyRef`, or a projected volume — that does not exist in the namespace, exists but lacks the named key, or lives in a different namespace (objects are namespace-scoped and cannot be referenced across namespaces). The kubelet refuses to materialize the container until the reference resolves.

## Diagnosis
- `kubectl -n {namespace} describe pod {pod}` — the event names the exact missing object or key.
- `kubectl -n {namespace} get configmap,secret` to confirm whether it exists and is in the right namespace.
- Cross-check the pod spec's `env`/`envFrom`/`volumes` references against the actual object name and keys (`kubectl -n {namespace} get configmap NAME -o yaml`).

## Remediation
KubePilot never creates config or Secrets and does not propose a change here: it names the missing object and leaves the rest to you. Either restore the ConfigMap/Secret with the expected keys in the same namespace, or correct the reference in the pod spec. The kubelet retries by itself once the reference resolves.

## Prevention
Manage config and the workloads that consume it together (same Helm release / kustomization) so references stay in sync, validate references in CI before apply, use checksum annotations to roll pods when config changes, and keep Secrets in the same namespace as their consumers.
