---
name: privileged-pod
title: "PrivilegedPod — container runs privileged, as root, or mounts the host"
reasons: [PrivilegedPod]
severity: high
risk: high
auto: false
summary: "Turn off privileged mode and privilege escalation for the container."
action: drop-privileges
verb: patch
target: Deployment
patch_json: '{"spec":{"template":{"spec":{"containers":[{"name":"{container}","securityContext":{"privileged":false,"allowPrivilegeEscalation":false}}]}}}}'
verify:
  - kubectl -n {namespace} rollout status {resource} --timeout=120s
  - kubectl -n {namespace} get {resource} -o jsonpath='{.spec.template.spec.containers[?(@.name=="{container}")].securityContext}'
rollback:
  - kubectl -n {namespace} rollout undo {resource}
references:
  - https://kubernetes.io/docs/tasks/configure-pod-container/security-context/
  - https://kubernetes.io/docs/concepts/security/pod-security-standards/
---

## Symptoms
A workload runs with `securityContext.privileged: true`, as UID 0, with `allowPrivilegeEscalation`, extra Linux capabilities (e.g. `SYS_ADMIN`, `NET_ADMIN`), `hostPath` volumes, or host namespaces (`hostNetwork`/`hostPID`). KubePilot reports three of these: privileged mode, an explicit UID 0, and `hostPath`. Pod Security Admission or a policy engine flags it as violating the `restricted` or `baseline` profile.

## Root cause
The container has been granted host-level power it almost never needs. A privileged container effectively has root on the node: it can access host devices, escape the container boundary, and tamper with other workloads. This is a misconfiguration / supply-chain risk, not a crash, but it dramatically widens the blast radius of any compromise.

## Diagnosis
- `kubectl -n {namespace} get pod {pod} -o jsonpath='{.spec.containers[*].securityContext}'` to inspect privileged/capabilities/runAsUser.
- Check pod-level `spec.securityContext`, `hostPath` volumes, and `hostNetwork`/`hostPID`/`hostIPC` flags.
- Determine whether the elevation is actually required (CNI/CSI/agent daemonsets sometimes legitimately need it) before stripping it.

## Remediation
KubePilot classifies this as HIGH risk and always asks, because removing privileges can break a workload that depends on them. The patch turns off `privileged` and `allowPrivilegeEscalation` on that one container and nothing else. A pod that is flagged only for running as UID 0 or for a `hostPath` volume gets no patch: this one would not change either, and whether they are needed is a question for the owner. Once the workload is stable without privileges, continue by hand with `runAsNonRoot: true`, dropping all capabilities, and removing host mounts.

## Prevention
Enforce the `restricted` Pod Security Standard via Pod Security Admission, gate manifests with Kyverno/Gatekeeper policies that reject privileged or root containers, scan images and IaC in CI, and keep node-level agents (CNI/CSI) in tightly-scoped namespaces exempt from the global policy.
