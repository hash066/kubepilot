---
name: imagepullbackoff
title: "ImagePullBackOff — kubelet cannot pull the container image"
reasons: [ImagePullBackOff, ErrImagePull]
severity: high
risk: medium
auto: false
summary: "Roll back to the previous revision, after a human has checked that it worked."
action: rollback-to-previous
verb: rollout_undo
target: Deployment
to_revision: "{previous_revision}"
verify:
  - kubectl -n {namespace} rollout status {resource} --timeout=120s
  - kubectl -n {namespace} get {resource}
rollback:
  - kubectl -n {namespace} rollout undo {resource}
references:
  - https://kubernetes.io/docs/concepts/containers/images/
  - https://kubernetes.io/docs/tasks/configure-pod-container/pull-image-private-registry/
---

## Symptoms
Pods sit in `ImagePullBackOff` or transiently `ErrImagePull` and never start. Events show `Failed to pull image … manifest unknown`, `not found`, `unauthorized`, or `no basic auth credentials`. Restart count stays at 0 because the container is never created.

## Root cause
The kubelet cannot obtain the image. Typical causes: a misspelled repository or a tag that does not exist (a stale or rolled-back tag), the wrong registry host, a private registry with no `imagePullSecret` attached to the pod or service account, an expired/rotated credential, or rate-limiting from the upstream registry (e.g. Docker Hub anonymous pulls).

## Diagnosis
- `kubectl -n {namespace} describe pod {pod}` and read the `Events` — the exact pull error (`not found` vs `unauthorized`) tells you whether it is a reference problem or a credentials problem.
- Verify the tag exists in the registry independently (`docker manifest inspect` or the registry UI).
- For private registries, confirm the secret exists and is linked: `kubectl -n {namespace} get secret` and check the pod spec's `imagePullSecrets`.

## Remediation
KubePilot classifies this as MEDIUM risk and requires approval. If an earlier revision exists it proposes rolling back to exactly that one. KubePilot does not know whether that revision ever ran, so check `rollout history` before approving. If this is the first revision there is nothing to go back to, and it says so. To fix forward by hand: correct the tag, or create or refresh the registry secret and attach it to the service account. Avoid `:latest`, which makes this failure recur silently.

## Prevention
Pin images to immutable digests or versioned tags, run an admission policy that rejects unknown registries, mirror critical images into a private registry to dodge upstream rate limits, and validate that referenced tags exist in CI before the manifest is applied.
