# KubePilot

[![CI](https://github.com/hash066/kubepilot/actions/workflows/ci.yml/badge.svg)](https://github.com/hash066/kubepilot/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://github.com/hash066/kubepilot/blob/master/LICENSE)

**Kubernetes remediation that can only do five things.**

KubePilot finds broken workloads, matches each fault to a playbook, and turns the playbook into one small, validated `kubectl` action. Low-risk actions are applied automatically. Everything else waits for a person, with the reason. No model is involved unless you configure one, and a model never gets to approve its own idea.

![KubePilot run against the bundled simulated cluster](https://raw.githubusercontent.com/hash066/kubepilot/master/docs/demo.svg)

## Try it in a minute

No cluster, no API key, no dependencies beyond Python 3.11:

```bash
pipx install git+https://github.com/hash066/kubepilot
kubepilot demo                # the full loop against bundled broken workloads
```

Then, against a cluster, starting with commands that change nothing:

```bash
kubepilot scan                # what is broken
kubepilot run --dry-run       # what it would do about it, and why
kubepilot run                 # one real pass: apply low-risk fixes, queue the rest
kubepilot fix <id>            # review and approve a queued fix
```

`run` acts on your current kubeconfig context and prints its name first.

## What makes it safe to leave running

The interesting question about automatic remediation is not whether it can fix things, but what happens when it is wrong. KubePilot's answer is to make the space of possible actions very small.

**Five verbs, four kinds.** `set_resources`, `rollout_restart`, `rollout_undo`, `scale` and `patch`, on Deployments, StatefulSets, DaemonSets and HPAs. `delete`, `exec`, `apply` and `drain` have no representation in the action type. Commands run as argument lists, never through a shell.

**A patch touches a short list of fields.** One named container's security context, resources and probe timings, or the replica bounds of an HPA. Security fields accept only their hardened value. An image, a command, an environment variable or a volume cannot be expressed.

**Approval does not unlock more.** Command strings from a playbook or a model go through the same checks. Saying yes can change something only through the same five operations. Beyond that, only read-only `kubectl` commands run.

**The right workload, or none.** The target comes from the pod's owner references, not from its name, and only the container at fault is changed.

**"Healed" means healthy.** A fix counts only when the rollout completes. If the fault is still there on the next scan, the incident reopens, and a scan that could not read something does not count as good news.

**It knows when to stop.** Three automatic attempts per workload in 24 hours, then it asks: memory that keeps growing is a leak. Automatic memory increases stop at 4Gi.

**It stays out of the way of others.** Workloads managed by Argo CD or Flux are not changed directly, system namespaces are off limits for automatic fixes, and `kubepilot.dev/auto: "false"` on a workload opts it out.

**In the cluster, RBAC repeats the limits.** The [ClusterRole](https://github.com/hash066/kubepilot/blob/master/deploy/rbac.yaml) grants reads plus `patch` on those four kinds. No Secrets, no create, no delete, no exec. RBAC cannot restrict *which fields* a patch touches; that part is enforced in code.

The full threat model, including what KubePilot does not protect against, is in [SECURITY.md](https://github.com/hash066/kubepilot/blob/master/SECURITY.md).

## Tested by breaking a real cluster

On every pull request, CI creates a [kind](https://kind.sigs.k8s.io) cluster, deploys KubePilot with its real ServiceAccount, breaks things, and then checks the cluster itself rather than KubePilot's own report. The script is [`deploy/smoke-test.sh`](https://github.com/hash066/kubepilot/blob/master/deploy/smoke-test.sh).

| Broken or tempting | What has to happen |
|---|---|
| App that needs more memory than its limit | Limit raised by 50%, both replicas running, no human involved |
| Deploy with an image that does not exist | Waits. After approval, rolls back to the previous revision by number |
| Crash loop on its very first revision | Waits, and says there is nothing to roll back to |
| Privileged container | Waits |
| No memory limit, and no usage data to size one | Waits, because a limit would be a guess |
| Missing Secret, impossible memory request, blind autoscaler | Waits, and shows the cause |
| Workload annotated `kubepilot.dev/auto: "false"` | Reported, never changed automatically |
| Healthy Deployment `shop` next to a flagged StatefulSet `shop-db` | `shop` is not touched |
| Healthy 2Gi app next to a sidecar without a limit | The app keeps its 2Gi |
| Policy kill-switch flipped in the ConfigMap | The running pod holds the next fix, without a restart |

**Status:** v0.1, alpha. It has been tested on kind, not run in production. If you try it on something you care about, start with `--dry-run`.

## Playbooks are Markdown files

A playbook (a "skill") says which fault it handles, how risky the fix is, and which bounded action to take. It lives in Git and is reviewed like code.

```markdown
---
name: oomkilled
reasons: [OOMKilled]
severity: high
risk: low            # low risk and auto: true → may be applied automatically
auto: true
action: bump-memory-limit
verb: set_resources
target: Deployment                # the workload that owns the pod
limits: [memory={new_limit}]      # computed from the container that was killed
verify:
  - kubectl -n {namespace} rollout status {resource} --timeout=120s
rollback:
  - kubectl -n {namespace} rollout undo {resource}
---
```

| Playbook | Handles | Risk | Automatic |
|---|---|---|---|
| `oomkilled` | Container killed for memory | low | yes |
| `missing-resource-limits` | No memory limit | low | yes, if metrics-server can say what it uses |
| `high-restarts` | Many restarts, the last one within the hour | low | yes |
| `crashloopbackoff` | Crash loop | medium | no, proposes a rollback |
| `imagepullbackoff` | Image cannot be pulled | medium | no, proposes a rollback |
| `stuck-rollout` | Rollout past its deadline | medium | no, proposes a rollback |
| `hpa-misconfiguration` | Autoscaler cannot act | medium | no, adds a missing CPU request |
| `privileged-pod` | Privileged or root container, or host mount | high | no, proposes a patch for `privileged: true`, the rest is reported only |
| `config-error` | Missing ConfigMap or Secret | medium | no, inspection only |
| `probe-failure` | Readiness probe never passes | medium | no, inspection only |
| `unschedulable-pod` | No node fits | high | no, inspection only |
| `node-pressure` | Node low on memory, disk or PIDs | high | no, inspection only |
| `dns-failure`, `overprovisioned` | Runbooks to read, no detector yet | medium | no |

To add your own, copy the library, point `KUBEPILOT_SKILLS_DIR` at it and drop in a file. The schema is in [skills/README.md](https://github.com/hash066/kubepilot/blob/master/skills/README.md).

## How a pass works

```
scan → match a playbook → build the action → policy → apply → verify → audit
             │                   │              │
             │                   │              └─ not automatic: pull request or approval queue
             │                   └─ does not fit the five verbs, or the facts are missing: ask a human
             └─ application crash: optionally ask a model to explain the scrubbed logs
```

Before changing anything live, KubePilot re-reads the workload. If a rollout is in progress it leaves it for the next pass, and if it cannot read the workload it leaves it alone.

### Policy

```bash
kubepilot policy show
kubepilot policy set require_approval_all=true     # kill-switch: nothing is automatic
kubepilot policy set auto_max_memory=2Gi
kubepilot policy set protected_namespaces=payments   # on top of the system namespaces
```

If the policy file cannot be parsed, automation switches off instead of falling back to defaults.

### Pull requests instead of direct changes

With `git_repo` and a `GITHUB_TOKEN` configured, a fix that needs approval and can be written as desired state becomes a pull request against your manifests, for a person to merge and Argo CD or Flux to apply. See it without a cluster: `kubepilot run --sim --pr`.

### Audit trail

Every decision is one JSON line in `~/.kubepilot/audit.jsonl`, chained by hash. `kubepilot audit --verify` finds edits, deletions and reordering. It cannot see that the newest entries were cut off, so send the pod's output to your log store as well.

## Where a model fits, and where it does not

It is off by default. When you turn it on, it is asked about application crashes, whose cause is in the logs, and it returns an explanation that is shown next to the plan. It cannot trigger an action.

Logs are reduced to the last 100 relevant lines and scrubbed first: passwords, tokens, private keys, authorization headers, credentials in URLs, common provider key formats, e-mail and IP addresses. That is pattern matching, so it is a strong filter and not a guarantee. If log lines may not leave the cluster at all, use a local model.

| `KUBEPILOT_LOG_PROVIDER` | What it uses |
|---|---|
| `off` (default) | Nothing leaves the machine |
| `ollama` | A local model at `KUBEPILOT_OLLAMA_HOST` |
| `openai` | Any OpenAI-compatible endpoint: `KUBEPILOT_LLM_BASE_URL`, `KUBEPILOT_LLM_MODEL`, `KUBEPILOT_LLM_KEY` |
| `remote` | A [proxy](https://github.com/hash066/kubepilot/tree/master/proxy) you host, at `KUBEPILOT_CLOUD_URL` |

These need the `llm` extra: `pipx install 'kubepilot[llm] @ git+https://github.com/hash066/kubepilot'`.

## Run it in a cluster

```bash
docker build -t ghcr.io/hash066/kubepilot:v0.1.0 .   # then push it, or `kind load` it
kubectl apply -k deploy/
kubectl -n kubepilot-system logs -f deploy/kubepilot
```

The pod runs as non-root with a read-only filesystem and no Linux capabilities. Details, the pull request setup and tuning are in [deploy/README.md](https://github.com/hash066/kubepilot/blob/master/deploy/README.md). It can also expose Prometheus metrics and send Slack or webhook events ([docs/integrations.md](https://github.com/hash066/kubepilot/blob/master/docs/integrations.md)).

## Commands

| Command | What it does |
|---|---|
| `scan`, `status`, `watch` | Find faults, summarise the cluster, refresh live |
| `plan [ID]`, `diagnose [ID]` | Show the fix, its risk, and whether policy allows it |
| `run [--dry-run]`, `loop --auto` | One pass, or run continuously |
| `fix [ID]` | Review and approve (`--dry-run`, `--yes`, `--pr`) |
| `rollback ID` | Undo the last change KubePilot made for this incident |
| `check --fail-on high` | Exit non-zero if there are open incidents, for CI |
| `incidents`, `audit [--verify]` | History |
| `skills`, `policy`, `config`, `init`, `demo` | Setup and exploration |

Every command that looks at a cluster accepts `--sim`, `-n/--namespace` and `--context`. The ones that report something (`status`, `scan`, `plan`, `diagnose`, `check`, `incidents`, `audit`, `skills`, `policy`, `config`) also accept `--json`. `kubepilot config` shows the active settings, and `kubepilot init` writes a commented config file.

## Contributing

```bash
pip install -e '.[dev]'
pytest && ruff check kubepilot tests
./deploy/smoke-test.sh        # needs docker, kind and kubectl
```

The core uses the standard library only; anything that needs a package belongs in the `llm` extra. If you find a way to make KubePilot do something it should not, please [report it privately](https://github.com/hash066/kubepilot/security/advisories/new).

Apache-2.0.
