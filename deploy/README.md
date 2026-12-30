# Running KubePilot in your cluster

This deploys `kubepilot loop --auto` as a single-replica Deployment in the
`kubepilot-system` namespace. The **RemediationPolicy** becomes the gate (no terminal
needed): low-risk structured fixes auto-apply; medium/high-risk declarative fixes open a
GitOps PR (if configured) or wait; imperative/unstructured fixes wait for a human.

## Quick start

```bash
# 1. Build & push the image (or use your registry / a prebuilt tag).
docker build -t ghcr.io/hash066/kubepilot:v0.1.0 .
docker push   ghcr.io/hash066/kubepilot:v0.1.0

# 2. (optional) Enable the PR path for medium/high-risk fixes.
kubectl create namespace kubepilot-system
kubectl -n kubepilot-system create secret generic kubepilot-secrets \
  --from-literal=GITHUB_TOKEN=ghp_your_fine_grained_pat

# 3. Apply everything.
kubectl apply -k deploy/

# 4. Watch — the audit trail is the pod's structured stdout.
kubectl -n kubepilot-system logs -f deploy/kubepilot
```

> `secret.example.yaml` is **excluded** from `kustomization.yaml` on purpose — create the
> real Secret with the command above. Skip step 2 entirely to keep medium/high-risk fixes
> in the approval queue (the loop still auto-heals low-risk).

## What gets created

| File | Object | Notes |
|---|---|---|
| `namespace.yaml` | Namespace `kubepilot-system` | |
| `serviceaccount.yaml` | ServiceAccount `kubepilot` | the pod's identity |
| `rbac.yaml` | ClusterRole + binding | **the action allowlist in RBAC form** (see below) |
| `configmap.yaml` | ConfigMap `kubepilot-config` | `policy.toml` + `config.toml`, the source of truth |
| `pvc.yaml` | PVC `kubepilot-state` | durable state / audit / kubeconfig |
| `deployment.yaml` | Deployment `kubepilot` | hardened, non-root, read-only rootfs |
| `secret.example.yaml` | (example only) | template for `kubepilot-secrets` |

## RBAC = the allowlist, in RBAC form

The ClusterRole grants reads for detection plus **only** the mutating verbs the bounded
action compiler can emit:

- `pods`, `pods/log`, `events` — get/list/watch (detection + log RCA)
- `nodes` and `pods.metrics.k8s.io`: read (node pressure, sizing limits from usage)
- `deployments` / `statefulsets` / `daemonsets` — get/list/watch/**patch**
- `deployments/scale` / `statefulsets/scale` — get/**patch** (the `scale` verb)
- `replicasets` / `controllerrevisions` — get/list/watch (`rollout undo` history)
- `horizontalpodautoscalers` — get/list/watch/**patch**

No `create`, `update`, `delete`, `exec`, `secrets`, or wildcards — the same things the compiler
refuses to represent. A test ([`../tests/test_deploy_rbac.py`](../tests/test_deploy_rbac.py))
keeps the manifest honest.

## Configure the GitOps PR path

Set the repo coordinates in the ConfigMap (`config.toml`) and the token in the Secret:

```toml
# configmap.yaml → data.config.toml
git_repo = "your-org/cluster-config"
git_base_branch = "main"
git_manifest_path = "clusters/{namespace}/{workload}.patch.json"
```

The token (`GITHUB_TOKEN`) should be a **fine-grained PAT scoped to that one repo** with
Contents + Pull requests: write. Its only power is opening a PR — it never talks to the
cluster. KubePilot does not self-merge; a human reviews and merges, and Argo/Flux reconciles.

## Tuning

- **Read-only first**: change the Deployment args to `["loop"]` (drop `--auto`) to preview
  without applying, or `["loop","--auto","--no-pr"]` to force the terminal queue.
- **Policy**: edit `policy.toml` in the ConfigMap (`auto_max_risk`, `require_approval_all`)
  and apply it. The loop re-reads the policy on every pass, so the kill-switch
  `require_approval_all = true` works without a restart (the kubelet takes up to a minute to
  refresh the mounted file). `kubepilot policy set` does not work inside the pod: the file is
  mounted read-only, so that the ConfigMap stays the one place where the policy is decided.
- **Opt a workload out**: `kubectl -n NAMESPACE annotate --overwrite deployment/NAME kubepilot.dev/auto=false`
  (or `statefulset/NAME`, `daemonset/NAME`).
- **Ephemeral / air-gapped**: swap the PVC for an `emptyDir` in `deployment.yaml` (audit
  still streams to stdout); leave `git_repo` unset to run fully offline.
- **Interval**: the `--interval` arg controls seconds between passes (default 30).

## Verify the manifests locally

```bash
kubectl kustomize deploy/            # render without applying
kubectl apply -k deploy/ --dry-run=client
```
