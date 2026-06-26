# KubePilot

> **Remediation playbooks you can version-control, test, and ship like application code.**

A CLI-first Kubernetes SRE loop that runs autonomously in your terminal: detect incidents, diagnose root causes (LLM or deterministic), match a skill playbook, apply the fix automatically if it's low-risk — or queue it for your approval if it isn't. Zero SaaS. Zero external dependencies. Runs offline.

```console
$ kubepilot loop --sim --auto
KubePilot 0.1.0 · sim mode · auto-apply: risk≤low
────────────────────────────────────────────────────
[scan]     8 incidents across 6 namespaces

[auto]  OOMKilled      shop/cart-api      low  → bump memory 128Mi→192Mi  ✓ resolved
[auto]  MissingLimits  data/analytics     low  → set default limits        ✓ resolved
[wait]  CrashLoop      shop/payments      med  → awaiting approval
[wait]  ImagePull      ml/recommender     med  → awaiting approval
[wait]  Unschedulable  ml/batch           high → awaiting approval

2 auto-healed · 3 awaiting approval · health 61% → 78%
```

No cluster? `kubepilot demo` runs the full loop against bundled broken-workload fixtures.

---

## Why KubePilot

Every other tool treats remediation as an add-on to an observability platform or SaaS dashboard. KubePilot treats it as **code you own**:

| | K8sGPT | Robusta | Komodor | KubePilot |
|---|---|---|---|---|
| Offline-first | ✗ | ✗ | ✗ | ✓ |
| Skills in Git | ✗ | partial | ✗ | ✓ |
| CLI-native UX | ✓ | ✗ | ✗ | ✓ |
| Approval gate | ✗ | ✗ | ✓ SaaS | ✓ local |
| stdlib-only | ✗ | ✗ | ✗ | ✓ |
| CI integration | ✗ | ✗ | ✗ | ✓ `check` |
| Audit trail | ✗ | partial | ✓ paid | ✓ JSONL |

The fix to "OOMKilled containers" is always the same. So are the fixes to ImagePullBackOff, CrashLoopBackOff with a missing env var, and unschedulable pods with resource contention. **A Markdown file can encode that.** KubePilot does.

---

## Install

```bash
pip install kubepilot          # or: pipx install kubepilot
```

No required dependencies — stdlib only. `kubectl` is only needed for live cluster mode.

Try it immediately with no cluster and no API key:

```bash
kubepilot demo
```

---

## Skills — remediation as code

A **skill** is a Markdown file with a YAML frontmatter header. It declares which incident reasons it handles, its risk class, the exact `kubectl` commands to run, and rollback steps. KubePilot matches each incident to a skill by reason, evaluates the risk, and decides auto vs approve.

```markdown
---
name: oomkilled
title: "OOMKilled — container exceeded memory limits"
reasons: [OOMKilled]
severity: high
risk: low       # low → auto-apply under default policy
auto: true
summary: "Bump the memory limit by 1.5× to stop the OOM-killer loop."
action: bump-memory-limit
commands:
  - kubectl -n {namespace} set resources deployment/{workload} --limits=memory={new_limit}
verify:
  - kubectl -n {namespace} rollout status deployment/{workload} --timeout=120s
rollback:
  - kubectl -n {namespace} set resources deployment/{workload} --limits=memory=128Mi
references:
  - https://kubernetes.io/docs/tasks/configure-pod-container/assign-memory-resource/
---
```

**Add your own** by dropping a `.md` file into `skills/`. No code changes. The library ships with 14 skills covering the most common production incidents.

Browse the library:

```bash
kubepilot skills list
kubepilot skills show oomkilled
```

---

## Commands

| Command | What it does |
|---|---|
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

Default posture: **auto-apply low-risk, approve everything else**.

```
detect → diagnose → match skill
                         │
                  ┌──────┴──────┐
             risk≤low       risk>low
                 │               │
           AUTO-APPLY       AWAIT APPROVAL
                 │               │
              verify          kubepilot fix INC
                 │               │
               audit ←──────────┘
```

Change the threshold without touching code:

```bash
kubepilot policy set auto_max_risk=medium   # auto-apply medium-risk too
kubepilot policy set auto_remediate=false   # full approval mode
```

Everything is recorded in `~/.kubepilot/audit.jsonl` — approved by `policy:auto` or `human`.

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
| `KUBEPILOT_API_URL` | `http://localhost:8000` | Control-plane URL (for LLM diagnosis) |
| `KUBEPILOT_SKILLS_DIR` | `./skills` | Override the skills library path |
| `KUBEPILOT_HOME` | `~/.kubepilot` | State, audit log, config |
| `KUBEPILOT_NAMESPACE` | (all) | Default namespace |

OpenAI is optional — connect it via the [DevForge OS control plane](https://github.com/hash066/Forge). Without it, KubePilot uses its deterministic offline engine. The demo runs identically either way.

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

For code contributions: `python -m pytest` (36 tests, stdlib-only) and `ruff check kubepilot`.

---

## License

MIT
