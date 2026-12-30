# Changelog

## 0.1.0 (unreleased)

First release. Changes since the early previews on `master`:

**Fixed**
- Out-of-memory workloads are really fixed. They were treated as "mid-rollout", skipped, and still reported as healed.
- The target workload comes from owner references. It was guessed from the pod name, so a finding on StatefulSet `shop-db` could change Deployment `shop`.
- Only the container at fault is resized, not every container in the pod.
- Memory quantities such as `1.5Gi`, `512M` and plain bytes are read correctly.
- "Healed" requires a completed rollout. Deferred and inspection-only runs are reported as such.
- Rolling back a Deployment names a revision, so approving it twice cannot bring the broken version back.
- A scan that could not read a resource no longer marks its incidents as resolved.
- `run --dry-run` stores nothing, reports nothing and never opens a pull request.
- Editing the policy ConfigMap takes effect; the first copy used to win forever.
- `kubepilot demo` no longer erases the real incident history and audit trail.

**Security**
- Patches are limited to an allowlist of fields on one container; security fields accept only hardened values.
- Command strings: only `-n` may precede the verb, identity and cluster flags are refused, Secret contents cannot be printed, and mutations must be one of the five structured actions.
- Log scrubbing covers prefixed names (`DB_PASSWORD`), JSON, authorization headers, private keys and provider key formats.
- An unreadable policy file switches automation off, and system namespaces cannot be unprotected.
- Workloads whose opt-out or GitOps ownership cannot be read are not changed automatically.
- RBAC no longer grants `update`.
- The `remote` log provider has no default address.

**Added**
- Limits sized from observed usage, a circuit breaker, a memory ceiling, protected namespaces, a per-workload opt-out, and Argo CD / Flux detection.
- Detectors for failing readiness probes and node pressure.
- `run --dry-run`, `audit --verify`, and a reason next to every held fix.
- An end-to-end test on a real cluster, in CI.
