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

A skill declares a typed action (`verb`, `target`, validated params) and the
[action compiler](kubepilot/actions.py) turns it into a fixed kubectl argv.

| Allowed | Not representable |
| --- | --- |
| `set_resources`, `rollout_restart`, `rollout_undo`, `scale`, `patch` | `delete`, `exec`, `apply`, `create`, `run`, `replace`, `edit`, `cp`, `attach`, `port-forward`, `drain`, `cordon`, `taint` |

Targets are Deployments, StatefulSets, DaemonSets and HorizontalPodAutoscalers. Parameters are
bounded too:

- `set_resources` must name one container, and quantities must be plausible.
- `scale` accepts 1 to 1000 replicas. Scaling to zero is an outage, not a fix.
- `patch` accepts an allowlist of fields: security context (hardened values only), resources
  and probe timings on exactly one named container, or the replica bounds of an HPA. Images, commands,
  environment, volumes, service accounts and `$patch` directives are refused.

## 3. Only the compiler's output may auto-apply

The [policy gate](kubepilot/policy.py) enforces one cardinal rule:

> **A plan is eligible for auto-apply only if it has a validated structured `action_spec`.**

Command strings, manual runbooks and model-authored fixes always route to a human, whatever
`auto` or `risk` they claim. On top of that, an automatic fix needs all of: `auto: true`, risk at
or below `auto_max_risk` (default `low`), a namespace that is not protected, a memory limit under
`auto_max_memory`, fewer than `auto_max_attempts` automatic attempts on that workload in 24 hours, no
opt-out annotation, and no Argo CD or Flux ownership. If the workload cannot be read to check the
last two, the fix waits. The system namespaces and `kubepilot-system` are always protected. `require_approval_all` overrides everything, and the
loop re-reads it on every pass. A policy file that cannot be parsed counts as
`require_approval_all = true`.

## 4. Approval does not unlock more

Skills may carry `commands:` strings, and a control plane may propose some. Each goes through
[`actions.safe_kubectl_argv`](kubepilot/actions.py), also after a human said yes:

- only `-n`/`--namespace` may come before the verb, so a flag cannot disguise a verb;
- flags that switch identity, cluster or input (`--as`, `--token`, `--context`, `--kubeconfig`,
  `-f`, `--raw`) are refused;
- Secrets can be listed and described, but not printed;
- a command that changes something must be one of the five actions above, on the same kinds,
  with the same parameter checks, and it must name its namespace.

One command that does not pass stops the whole plan.

## 5. The right target, in the right state

- The target is the controller in the pod's owner references. It is never derived from the pod
  name. A pod whose owner is unknown, or is a Job or a custom controller, is never changed.
- Before a change, KubePilot re-reads the live object, for a playbook's action and for an approved
  command alike. A rollout in progress defers the fix, an object already in the desired state is
  left alone, and one that cannot be read is not touched.
- A workload gets at most one change per pass. Rolling a Deployment back names the revision, so
  repeating it does not toggle, and `kubepilot rollback` undoes a recorded change once.
- A change to a workload is recorded as applied only if the rollout then completes, also when the
  plan came without a check of its own. New bounds on an HPA have no rollout; there, a fault that
  is still present on the next scan reopens the incident.

## 6. What a model sees, and what it can do

No model is configured by default. There are two optional ones, both asked only about application
crashes (`CrashLoopBackOff`, `HighRestarts`) and faults without a playbook:

- **Log analysis** ([`loganalysis/`](kubepilot/loganalysis/)) returns a reason, a confidence and
  a culprit. It is text shown next to the plan and has no way to express an action.
- **A control plane** you point `api_url` at may also propose commands. They are vetted as in
  section 4 and always wait for a human.

Text is scrubbed before it leaves the machine, once by the caller and again at the single point
all log providers sit behind ([`scrub.py`](kubepilot/loganalysis/scrub.py)): private keys,
passwords and tokens in `KEY=value`, JSON and flag form, authorization and cookie headers,
credentials in URLs, common provider key formats, long random strings, e-mail and IP addresses.

**This is pattern matching, not a guarantee.** A password logged as an ordinary word with nothing
around it looks like any other word. If log lines may not leave the cluster, use `ollama` or keep
the default, `off`.

Logs are also untrusted input. A log line that says "ignore your instructions" can at worst
produce a misleading explanation. Control characters are stripped before it is printed.

## 7. Audit

Decisions and changes are appended to `~/.kubepilot/audit.jsonl`: what was held and why, what was
run, who approved it (`policy:auto` or `human`), and the result. Each entry contains the SHA-256
of the previous one, so `kubepilot audit --verify` detects edits, deletions and reordering. It
cannot detect that the newest entries were cut off, or a full rewrite by someone who can write
the file. Shipping the pod's stdout to a separate log store covers both.

## 8. In-cluster deployment

- **RBAC** ([`deploy/rbac.yaml`](deploy/rbac.yaml)): reads for detection, plus `patch` on the four
  kinds and the scale subresource. No `create`, `update`, `delete`, `exec`, Secrets or wildcards.
  A unit test keeps the manifest that way and the end-to-end test asks the API server.
- **Pod**: non-root, read-only root filesystem, no privilege escalation, all capabilities dropped,
  `RuntimeDefault` seccomp.
- **Credentials**: the kubeconfig points at the mounted ServiceAccount token, which the kubelet
  rotates.

## Known limits

- RBAC cannot restrict which fields a `patch` changes. Someone who takes over the pod or its
  token can patch any Deployment, including its image. To narrow that, replace the ClusterRole
  with Roles in the namespaces you want managed, or add an admission policy for this identity.
- Someone who can change the skills directory or the policy can widen what is automatic, within
  the five actions. Protect both like deployment manifests.
- A rolling restart or a new limit is a real change to a running workload. "Low risk" means small
  and reversible, not free.
- Usage-based limits rely on current usage, not on a historical peak.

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
