# KubePilot security model

KubePilot acts on production clusters and runs an autonomous loop, so its safety
properties are part of the product, not an afterthought. This document is the threat
model — what KubePilot will and will not do, and why.

## Principle: skills are code, treated as code

A skill is a remediation playbook. It is executed, so it is reviewed, version-controlled,
and constrained like any other code path. KubePilot never trusts a skill (or an LLM, or a
log line) to hand it a command to run blindly.

## 1. No shell. Ever.

Every cluster mutation is a kubectl **argv** invoked with `shell=False`
([`cluster.run_kubectl`](kubepilot/cluster.py)). There is no string interpolation into a
shell anywhere in the codebase — a metacharacter (`;`, `|`, `` ` ``, `$()`) in any field is
inert *data*, never syntax. You can verify this:

```bash
grep -rn "shell=True" kubepilot/      # → no matches
```

## 2. Structured remediation, not arbitrary commands

The preferred remediation surface is a **bounded action compiler**
([`actions.py`](kubepilot/actions.py)). A skill declares a typed action — `verb`, `target`,
validated params — and KubePilot compiles it to a *fixed* kubectl argv. The verb set is a
**closed allowlist**:

| Allowed (structured) | Never representable |
| --- | --- |
| `set_resources`, `rollout_restart`, `rollout_undo`, `scale`, `patch` (strategic-merge) | `delete`, `exec`, `apply -f`, `create`, `run`, `replace`, `edit`, `cp`, `attach`, `port-forward`, `drain`, `cordon`, `taint` |

Targets are allowlisted too (Deployment / StatefulSet / DaemonSet / HorizontalPodAutoscaler).
There is no code path that turns skill input into a destructive verb — it is structurally
impossible, not merely discouraged.

## 3. Only the compiler's output may auto-apply

The policy gate ([`policy.py`](kubepilot/policy.py)) enforces one cardinal rule:

> **A plan is eligible for auto-apply only if it has a validated structured `action_spec`.**

Legacy `commands:` strings, manual runbooks, and LLM-authored fixes **always** route to a
human — regardless of the `auto`/`risk` they self-report. A malicious skill cannot smuggle a
raw command into the auto path by setting `auto: true`. Beyond that, auto-apply additionally
requires `auto: true` and `risk ≤ auto_max_risk` (default `low`), and respects the
`require_approval_all` kill-switch.

## 4. Legacy / manual commands are still vetted

Older or third-party skills may carry `commands:` strings (e.g. read-only inspection). Each
is run through [`actions.safe_kubectl_argv`](kubepilot/actions.py), which requires a plain
`kubectl` call with an allowlisted, never-forbidden sub-verb. Anything else marks the plan
`unsafe` and it is refused at execution time. Node-level disruption (`drain`/`cordon`) is
**not** executable even with approval — it stays documented in skill prose for the operator
to run by hand after reviewing PodDisruptionBudgets.

## 5. Reconcile guard (no races, idempotent)

Before mutating a live workload, KubePilot fetches its current state
([`remediator._reconcile_guard`](kubepilot/remediator.py)) and:

- **defers** if the workload is mid-rollout (`observedGeneration` behind `generation`, or
  replicas not converged) — no fixing a workload that is already changing;
- **short-circuits** if the workload already matches the desired state — no churn on repeat
  loop passes.

## 6. The model never sees secrets, and never blocks the loop

Tier-two log analysis ([`loganalysis/`](kubepilot/loganalysis/)) is the only place a language
model is used, and only for *opaque* application crashes (`CrashLoopBackOff`, `HighRestarts`,
or unmatched reasons). Structured failures are resolved deterministically and never reach a
model. Before any log line leaves the machine
([`loganalysis/scrub.py`](kubepilot/loganalysis/scrub.py)):

- it is **capped** to the last ~100 error lines (no raw multi-MB dumps);
- INFO/DEBUG noise is dropped;
- JWTs, `password=`/`token=` assignments, bearer tokens, connection-string credentials, and
  IPv4/IPv6 addresses are **redacted**.

Provider calls are wrapped so any failure (no `[llm]` extra, unreachable endpoint, invalid
output) degrades to "no log diagnosis" — the deterministic plan is never blocked.

## 7. Least privilege & audit

KubePilot acts through your existing kubectl context; grant it only the RBAC verbs the skills
you enable actually need — never cluster-admin. Every detection, diagnosis, applied command,
and approval (`policy:auto` vs `human`) is appended to `~/.kubepilot/audit.jsonl`.

## 8. In-cluster deployment

Run unattended, KubePilot is a single-replica Deployment ([`deploy/`](deploy/)) with a
deliberately small attack surface:

- **The ClusterRole is the action allowlist in RBAC form**
  ([`deploy/rbac.yaml`](deploy/rbac.yaml)) — reads for detection plus exactly the `patch` /
  `update` verbs the compiler emits (and `update` on the `scale` subresource). It grants no
  `create` / `delete` / `deletecollection` / `exec`, no `secrets`, and no resource wildcard.
  This is enforced by a test ([`tests/test_deploy_rbac.py`](tests/test_deploy_rbac.py)) so the
  manifest cannot silently drift to over-grant.
- **Hardened pod**: `runAsNonRoot`, `readOnlyRootFilesystem`, `allowPrivilegeEscalation:
  false`, all Linux capabilities dropped, `RuntimeDefault` seccomp.
- **kubeconfig** is synthesised at boot from the mounted ServiceAccount token; the pod has
  exactly the SA's RBAC and nothing more.
- **Audit to stdout**: with `KUBEPILOT_LOG_JSON=1`, every audit record is also emitted as a
  JSON line to the pod log, so `kubectl logs` / your log pipeline is a tamper-evident trail.

## 9. The GitOps PR token

The hybrid write model ([`gitops.py`](kubepilot/gitops.py)) opens a pull request for
medium/high-risk fixes instead of mutating the cluster. Its trust boundary:

- the `GITHUB_TOKEN` comes only from the environment / a mounted Secret — **never** from
  `config.toml` on disk;
- it should be a **fine-grained PAT scoped to one repo** (Contents + Pull requests: write).
  Its only capability is opening a PR — it has no path to the cluster API;
- the PR carries a **declarative strategic-merge patch** a human reviews and merges; KubePilot
  does not (and via RBAC cannot) self-merge;
- all GitHub calls are stdlib `urllib` over HTTPS, and any failure degrades to the terminal
  approval queue — the PR path can never block or crash the remediation loop.

## Reporting

Found a way to make KubePilot run something it shouldn't? Please open a private security
advisory on the GitHub repository rather than a public issue.
