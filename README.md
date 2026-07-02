# KubePilot

[![CI](https://github.com/hash066/kubepilot/actions/workflows/ci.yml/badge.svg)](https://github.com/hash066/kubepilot/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/kubepilot)](https://pypi.org/project/kubepilot/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

> **Remediation playbooks you can version-control, test, and ship like application code.**

A CLI-first Kubernetes SRE loop that runs autonomously in your terminal: detect incidents, diagnose the root cause, compile the fix into a **structured, bounded kubectl action** (never a shell string), apply it automatically if it's low-risk — or queue it for your approval if it isn't. The deterministic engine resolves ~90% of incidents with **zero tokens**; a tier-two model is consulted only for opaque application crashes, and only after the logs are scrubbed of secrets.

```console
$ kubepilot run --sim
🛰  KubePilot autonomous loop  ·  auto-remediate low-risk
[scan]  8 incidents across 6 namespaces

  ● [low]  data/analytics-worker  MissingLimits   → set-default-limits   (low risk)
      ↳ auto-remediating (low risk, policy-approved)…
      $ kubectl -n data set resources deployment/analytics-worker --requests=cpu=100m,memory=128Mi --limits=cpu=500m,memory=512Mi
      ✓ healed
  ● [high] shop/cart-api          OOMKilled       → bump-memory-limit    (low risk)
      ↳ auto-remediating (low risk, policy-approved)…  ✓ healed
  ● [critical] shop/payments-api  CrashLoopBackOff → rollback-to-last-good (medium risk)
      ⏸ awaiting human approval — needs approval

  2 auto-healed · 4 awaiting approval
```

No cluster? `kubepilot demo` runs the full loop against bundled broken-workload fixtures — no creds, no API key, no model.

---

## Why KubePilot

Every other tool treats remediation as an add-on to an observability platform or SaaS dashboard. KubePilot treats it as **code you own**:

| | K8sGPT | Robusta | Komodor | KubePilot |
|---|---|---|---|---|
| Deterministic-first (zero-token) | ✗ | partial | ✗ | ✓ |
| Skills in Git | ✗ | partial | ✗ | ✓ |
| CLI-native UX | ✓ | ✗ | ✗ | ✓ |
| Approval gate | ✗ | ✗ | ✓ SaaS | ✓ local |
| Structured patches, **no shell** | ✗ | ✗ | ✗ | ✓ |
| Zero-dependency core | ✗ | ✗ | ✗ | ✓ |
| CI integration | ✗ | ✗ | ✗ | ✓ `check` |
| Audit trail | ✗ | partial | ✓ paid | ✓ JSONL |

The fix to "OOMKilled containers" is always the same. So are the fixes to ImagePullBackOff, CrashLoopBackOff with a missing env var, and unschedulable pods with resource contention. **A Markdown file can encode that** — as a bounded, reviewable, structured action, not a blob of shell. KubePilot does.

> **Security is the product, not a footnote.** No shell, ever; a closed verb allowlist (`delete`/`exec`/`drain` are not representable); only the bounded compiler's output may auto-apply; logs are scrubbed before any model sees them. See **[SECURITY.md](SECURITY.md)**.

---

## Install

```bash
pip install kubepilot              # deterministic core — zero third-party deps
pip install 'kubepilot[llm]'       # + tier-two log analysis (adds pydantic)
pipx install kubepilot             # or, isolated; pipx run kubepilot demo for a one-shot try
```

The core is **standard-library only** — nothing reaches the network or a model. `kubectl` is used only in live mode (KubePilot inherits your existing kubeconfig auth, including cloud exec plugins). Try it immediately, no cluster and no key:

```bash
kubepilot demo                     # scripted end-to-end run on bundled fixtures
kubepilot run --sim                # one autonomous pass against the same fixtures
```

---

## Skills — remediation as code

A **skill** is a Markdown file with a YAML frontmatter header. It declares which incident reasons it handles, its risk class, and — for auto-eligible fixes — a **structured action** (`verb` + `target` + validated params) that KubePilot compiles to a fixed kubectl argv. No shell strings, no arbitrary commands.

```markdown
---
name: oomkilled
title: "OOMKilled — container exceeded memory limits"
reasons: [OOMKilled]
severity: high
risk: low            # low + auto:true → eligible for auto-apply
auto: true
summary: "Raise the memory limit ~1.5× and set a matching request floor."
action: bump-memory-limit
verb: set_resources               # ← bounded, allowlisted verb
target: Deployment                # ← allowlisted kind
limits:   [memory={new_limit}]    # ← validated params, templated against the incident
requests: [memory={new_value}]
verify:
  - kubectl -n {namespace} rollout status deployment/{workload} --timeout=120s
rollback:
  - kubectl -n {namespace} rollout undo deployment/{workload}
references:
  - https://kubernetes.io/docs/tasks/configure-pod-container/assign-memory-resource/
---
```

The allowed verbs are a closed set — `set_resources`, `rollout_restart`, `rollout_undo`, `scale`, `patch` (strategic-merge). Skills that need only inspection or human-run runbooks omit `verb:` and carry read-only `commands:` (always approval-gated). **Add your own** by dropping a `.md` file into `skills/`. No code changes. The library ships with 14 skills covering the most common production incidents.

Browse the library:

```bash
kubepilot skills list
kubepilot skills show oomkilled
```

---

## Commands

| Command | What it does |
|---|---|
| `kubepilot run` | **Quickstart** — one autonomous pass: auto-apply low-risk, queue the rest |
| `kubepilot status` | Cluster health snapshot: pods, cost waste, open incidents |
| `kubepilot scan` | One detection pass — list every incident found |
| `kubepilot diagnose [INC]` | AI root-cause analysis (offline engine or LLM) |
| `kubepilot plan [INC]` | Show the remediation plan without applying it |
| `kubepilot fix [INC]` | Approve and execute — `--auto` skips the prompt, `--dry-run` previews |
| `kubepilot loop` | Full autonomous loop: detect → diagnose → gate → apply → verify → repeat |
| `kubepilot watch` | Live terminal dashboard of cluster health |
| `kubepilot rollback INC` | Revert a remediation using the skill's rollback steps |
| `kubepilot check` | CI gate — exits non-zero if incidents at/above the threshold exist |
| `kubepilot audit` | View the append-only JSONL audit trail |
| `kubepilot incidents` | List recent incidents and their status |
| `kubepilot init` | Scaffold `~/.kubepilot/config.toml` + `policy.toml` |
| `kubepilot skills` | Browse the skills library |
| `kubepilot policy` | View or edit the RemediationPolicy |
| `kubepilot demo` | Full end-to-end demo against bundled fixtures (no cluster) |

**Global flags** — work on every command:

```
--sim            Use bundled fixtures (offline, no cluster, no creds)
--namespace NS   Scope to one namespace
--context CTX    Use a specific kubeconfig context
--json           Machine-readable JSON output
```

---

## Autonomy model

Default posture: **auto-apply low-risk, approve everything else** — and **only the bounded compiler's structured output is ever eligible for auto-apply.** Legacy command strings, manual runbooks, and LLM-authored fixes always route to a human, no matter what risk they self-report.

```
                       ┌──────────────── structured? ────────────────┐
detect → diagnose ─────┤                                             │
   │   (deterministic  │  yes → compile bounded action               │  no → manual /
   │    skills first)  │        ↓                                    │       legacy / LLM
   │                   │  policy gate: risk≤low & auto → AUTO-APPLY   │       → ALWAYS approve
   │                   │     else → PR (GitOps) ─or─ AWAIT APPROVAL   │
   └─ opaque crash? ───┘                ↓                            ↓
      (CrashLoop/…)            reconcile guard → apply → verify → audit
         ↓                     (skip if mid-rollout / already satisfied)
   tier-two model on
   SCRUBBED logs only
```

Change the threshold without touching code:

```bash
kubepilot policy set auto_max_risk=medium   # auto-apply medium-risk too
kubepilot policy set auto_remediate=false   # full approval mode
```

Everything is recorded in `~/.kubepilot/audit.jsonl` — approved by `policy:auto`, `human`, or surfaced as a `pull_request`.

### Hybrid write model — apply low, PR high

When a fix needs approval, KubePilot can open a **pull request** carrying the declarative patch instead of just queueing it. Low-risk structured fixes still apply directly; medium/high-risk declarative fixes (e.g. `drop-privileges`, `fix-hpa`) become a strategic-merge patch on a branch, for a human to merge and Argo/Flux to reconcile. Imperative fixes (`rollout_undo`) and unstructured ones stay in the terminal queue.

```bash
kubepilot run --sim --pr            # see it: low-risk heals, high-risk "opens a PR"
```

The PR path is live only when a repo **and** a `GITHUB_TOKEN` are configured (`git_repo` + the token from the environment / a mounted Secret). The token's only power is opening PRs — it never touches the cluster. It's all stdlib (`urllib`), so the zero-dependency core is unchanged.

---

## Run it in your cluster

The same loop runs unattended as a Deployment: the **RemediationPolicy** (not a human at a terminal) becomes the gate, and the pod heals continuously.

```bash
# 1. (optional) enable the PR path for medium/high-risk fixes
kubectl create namespace kubepilot-system
kubectl -n kubepilot-system create secret generic kubepilot-secrets \
  --from-literal=GITHUB_TOKEN=ghp_your_fine_grained_pat

# 2. deploy
kubectl apply -k deploy/

# 3. watch it work — the audit trail is the pod's structured stdout
kubectl -n kubepilot-system logs -f deploy/kubepilot
```

The bundled **ClusterRole is the action allowlist in RBAC form** — reads for detection plus only the `patch`/`update` verbs the compiler emits; no `create`/`delete`/`exec`, no `secrets`, no wildcards. The pod runs non-root, read-only-rootfs, all caps dropped. Full guide: **[deploy/README.md](deploy/README.md)**.

### Integrations — no new dashboard

KubePilot surfaces in the tools you already run, not a pane of glass you have to adopt: a Prometheus **`/metrics`** endpoint (Grafana-ready) for state, and **Slack / generic webhooks** for events (fix applied, PR opened, remediation failed). Both stdlib-only, off by default. See **[docs/integrations.md](docs/integrations.md)**.

### Fleet mode (multi-cluster)

Optionally, many clusters can report snapshots + remediations to a control plane for one aggregated **fleet view** — set a `cluster_id` + `api_url` to turn it on (off by default; the core never phones home). This is the open-core → SaaS boundary. See **[docs/fleet.md](docs/fleet.md)**.

---

## CI integration

```yaml
# .github/workflows/cluster-health.yml
- name: KubePilot health gate
  run: kubepilot check --fail-on high
  # exits 1 if any high/critical incidents are open; blocks the deploy
```

---

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `KUBEPILOT_API_URL` | `http://localhost:8000` | Self-hosted control-plane URL (for LLM diagnosis) |
| `KUBEPILOT_SKILLS_DIR` | `./skills` | Override the skills library path |
| `KUBEPILOT_HOME` | `~/.kubepilot` | State, audit log, config |
| `KUBEPILOT_NAMESPACE` | (all) | Default namespace |
| `KUBEPILOT_LOG_PROVIDER` | `off` | Tier-two log RCA: `off` · `openai` · `ollama` · `remote` |
| `KUBEPILOT_LLM_BASE_URL` | (unset) | OpenAI-compatible endpoint (Nebius/OpenAI/…) for `openai` |
| `KUBEPILOT_LLM_MODEL` | (unset) | Model id for the `openai` provider |
| `KUBEPILOT_LLM_KEY` | (unset) | Your LLM API key (env only) — all three engage the AI |
| `KUBEPILOT_OLLAMA_HOST` | `http://localhost:11434` | Air-gapped local model endpoint |
| `KUBEPILOT_GIT_REPO` | (unset) | GitOps PR target `owner/repo` for the hybrid write model |
| `GITHUB_TOKEN` | (unset) | PR token (env / mounted Secret only) — enables the PR path |
| `KUBEPILOT_CLUSTER_ID` | (unset) | Name this cluster to enable the fleet uplink (with `api_url`) |
| `KUBEPILOT_METRICS_PORT` | (unset) | Serve Prometheus `/metrics` on this port during `loop` |
| `KUBEPILOT_SLACK_WEBHOOK` | (unset) | Slack incoming-webhook URL for event notifications |
| `KUBEPILOT_WEBHOOK_URL` | (unset) | Generic JSON webhook (PagerDuty/Lambda/n8n/…) for events |

**The deterministic engine is fully offline and needs nothing.** It alone resolves the structured ~90% (OOMKilled, ImagePull, ConfigError, …) at zero token cost — the `demo` and `--sim` runs use only this. The tier-two model is **opt-in** and consulted *only* for opaque application crashes (`CrashLoopBackOff`, `HighRestarts`):

- **`off`** (default) — deterministic only. No model, no network. Nothing is configured out of the box, so nothing is sent anywhere.
- **`openai`** (BYO key) — point at any OpenAI-compatible endpoint with **your own** key:
  ```bash
  export KUBEPILOT_LLM_BASE_URL=https://api.studio.nebius.ai/v1   # Nebius / OpenAI / Together / vLLM
  export KUBEPILOT_LLM_MODEL=Qwen/Qwen2.5-Coder-7B-Instruct
  export KUBEPILOT_LLM_KEY=...                                    # engages only when all three are set
  ```
- **`ollama`** (air-gapped) — a local model; nothing leaves the machine. Needs the `[llm]` extra.
- **`remote`** (keyless for users) — point `KUBEPILOT_CLOUD_URL` at a [proxy](proxy/) you host that holds the key; testers get AI with no key of their own. Great for giving out a hosted trial.

The first three need `pip install 'kubepilot[llm]'`. Logs are capped and stripped of JWTs, passwords, tokens, and IPs **before** anything is sent ([scrub.py](kubepilot/loganalysis/scrub.py)). See [SECURITY.md](SECURITY.md).

---

## Skills library (14 built-in)

| Skill | Incident | Risk | Auto |
|---|---|---|---|
| `oomkilled` | OOMKilled | low | ✓ |
| `high-restarts` | HighRestarts | low | ✓ |
| `missing-resource-limits` | MissingLimits | low | ✓ |
| `overprovisioned` | OverProvisioned | low | ✓ |
| `crashloopbackoff` | CrashLoopBackOff | medium | ✗ |
| `imagepullbackoff` | ImagePullBackOff, ErrImagePull | medium | ✗ |
| `probe-failure` | ReadinessFailed, LivenessFailed | medium | ✗ |
| `stuck-rollout` | RolloutStuck | medium | ✗ |
| `hpa-misconfiguration` | HPAMisconfigured | medium | ✗ |
| `config-error` | CreateContainerConfigError | medium | ✗ |
| `dns-failure` | DNSFailure | medium | ✗ |
| `privileged-pod` | PrivilegedPod | high | ✗ |
| `unschedulable-pod` | Unschedulable | high | ✗ |
| `node-pressure` | NodePressure | high | ✗ |

---

## Contributing

Drop a `.md` file in `skills/` — that's it. See [`skills/README.md`](skills/README.md) for the schema.

For code contributions: `python -m pytest` (95 tests) and `ruff check kubepilot`. The core stays standard-library-only; anything that needs pydantic belongs under the `[llm]` extra.

---

## License

Apache-2.0
