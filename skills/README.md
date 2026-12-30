# KubePilot Skills Library

A **skill** is a remediation playbook for one class of Kubernetes incident. Each skill is a single
Markdown file with a YAML frontmatter block (the machine-readable contract the KubePilot engine
parses) followed by a human-readable body. When a detector emits an incident `reason`, KubePilot
matches it to the skill whose `reasons` list contains that reason, then uses the frontmatter to
decide whether to apply the fix automatically or request human approval.

## Frontmatter schema

The frontmatter is read by a deliberately simple parser. Every skill declares this metadata:

| Key | Form | Meaning |
| --- | --- | --- |
| `name` | scalar | kebab-case id; MUST equal the filename without `.md`. |
| `title` | quoted scalar | Human-readable title. |
| `reasons` | inline list | Detector reason strings this skill handles, e.g. `[OOMKilled]`. |
| `severity` | scalar | `critical` \| `high` \| `medium` \| `low`. |
| `risk` | scalar | `low` \| `medium` \| `high` — drives auto vs. approve. |
| `auto` | scalar | `true` \| `false` — eligible for auto-remediation. |
| `summary` | quoted scalar | One line describing the fix. |
| `action` | scalar | Short kebab action id, e.g. `bump-memory-limit`. |
| `verify` | block list | Read-only commands that confirm the fix worked. Without a `rollout status` among them, KubePilot adds one. In a manual skill they are shown, not run. |
| `rollback` | block list | Commands that undo the fix. For a Deployment, KubePilot adds the revision that was live before the change. |
| `references` | block list | Official kubernetes.io (or relevant) doc URLs. |

Then **one** remediation surface — prefer the structured form:

### Structured action (preferred — required to be auto-eligible)

| Key | Form | Meaning |
| --- | --- | --- |
| `verb` | scalar | One of `set_resources`, `rollout_restart`, `rollout_undo`, `scale`, `patch`. |
| `target` | scalar | `Deployment` means "the workload that owns the pod", whichever of the three kinds it is. `StatefulSet`, `DaemonSet` and `HorizontalPodAutoscaler` name that kind explicitly: the first two only apply to a pod that such a workload owns, the last to a finding about an autoscaler. |
| `requests` / `limits` | inline list | For `set_resources`: `[cpu=100m, memory=128Mi]` (templated). |
| `replicas` | scalar | For `scale`. |
| `to_revision` | scalar | Optional, for `rollout_undo`. |
| `patch_json` | quoted scalar | For `patch`: a one-line JSON object using only the [allowed fields](../SECURITY.md#2-structured-remediation-not-arbitrary-commands). |

KubePilot compiles a structured action to a **fixed kubectl argv** — no shell, no string
interpolation. The verb and target are closed allowlists; `delete`, `exec`, `drain`, `apply -f`
and friends are not representable. **Only a structured action is ever eligible for auto-apply.**

### `commands` (legacy / manual — always approval-gated)

| Key | Form | Meaning |
| --- | --- | --- |
| `commands` | block list | Templated `kubectl` strings, for inspection-only or human-run runbooks. |

Each `commands` string is vetted at runtime: it must be a plain `kubectl` call with an allowlisted
read verb (`get`, `describe`, `logs`, `top`, `explain`, `version`, `api-resources`, `rollout status`,
`rollout history`), or a write that is one of the five
structured actions and names its namespace. It is executed as argv, never through a shell. A skill that carries only `commands` (no `verb`) **never**
auto-applies, regardless of its `auto`/`risk` — it always routes to a human.

### Allowed value forms

The parser supports only three shapes — no nested maps, no folded (`>`) or literal (`|`) blocks:

- **Scalar on one line:** `risk: low`
- **Inline list:** `reasons: [OOMKilled, ErrImagePull]`
- **Block list** (each item on its own line, indented two spaces, prefixed with `- `):

  ```yaml
  commands:
    - kubectl -n {namespace} describe pod {pod}
    - kubectl -n {namespace} logs {pod} -c {container} --tail=50
  ```

Any string containing a `:` or other special characters MUST be wrapped in double quotes, e.g.
`summary: "Increase memory limit by 50%"`.

The frontmatter is delimited by `---` on its own line at the very top of the file and a closing
`---`. After the closing delimiter, the body has exactly these H2 sections:
`## Symptoms`, `## Root cause`, `## Diagnosis`, `## Remediation`, `## Prevention`.

## Placeholder conventions

Commands, verify, and rollback steps use literal templated placeholders that the engine substitutes
at remediation time. Leave them literal in the skill file:

| Placeholder | Substituted with |
| --- | --- |
| `{namespace}` | The incident's namespace. |
| `{workload}` | The Deployment/StatefulSet/DaemonSet name (or node name for node-scoped skills). |
| `{resource}` | The owning workload as kubectl wants it, e.g. `statefulset/db`. |
| `{pod}` | The affected pod name. |
| `{name}` | The object the finding is about: the pod, or the HPA, Deployment or node. |
| `{container}` | The affected container name. |
| `{new_limit}` | The current memory limit of that container plus 50%. |
| `{cpu_request}`, `{memory_request}`, `{memory_limit}` | Sized from observed usage if metrics-server has it, never below what is already set. Without usage data: 100m, 128Mi and 512Mi, or the existing value. |
| `{previous_revision}` | The Deployment revision a rollback restores. |

## Autonomy and risk model

KubePilot runs under an **approve-only + auto-low-risk** policy:

- A skill is auto-applied **only** when it has a structured `verb` **and** `risk: low` **and**
  `auto: true`. These are reversible, low-blast-radius fixes (rolling restarts, bumping a memory
  limit, setting requests) compiled to a bounded kubectl action.
- **Everything else requires human approval** before KubePilot acts — any `medium`/`high` risk, any
  skill with `auto: false`, and **any skill without a structured action** (manual/legacy `commands`).
  The bounded compiler's output is the *only* thing that auto-applies; a raw command string never
  does, no matter what `auto`/`risk` it declares.

`severity` describes how urgent the incident is; `risk` describes how dangerous the *fix* is. A
critical incident can still have a non-auto fix (e.g. CrashLoopBackOff), and a low-severity issue
can be safely automated (e.g. MissingLimits). The two are independent.

## Adding your own skill

1. Create `skills/<name>.md` where `<name>` is kebab-case and matches the `name` key.
2. Copy the frontmatter from a similar skill (e.g. [`oomkilled.md`](oomkilled.md) for a structured
   action, [`node-pressure.md`](node-pressure.md) for a manual one), respecting the allowed value forms.
3. Set `reasons` to the detector reason string(s) your skill handles, pick `severity`/`risk`/`auto`
   honestly against the autonomy model (default to `auto: false` unless the fix is truly low-risk and
   reversible), and prefer a structured `verb`/`target` over raw `commands` wherever possible.
4. Add the five H2 body sections with accurate, specific Kubernetes guidance.
5. Add a row to the table below.

## Skill catalog

| Skill | Reasons | Severity | Risk | Auto |
| --- | --- | --- | --- | --- |
| oomkilled | OOMKilled | high | low | true |
| crashloopbackoff | CrashLoopBackOff | critical | medium | false |
| imagepullbackoff | ImagePullBackOff, ErrImagePull | high | medium | false |
| high-restarts | HighRestarts | high | low | true |
| missing-resource-limits | MissingLimits | low | low | true |
| overprovisioned (runbook, no detector) | OverProvisioned | low | medium | false |
| privileged-pod | PrivilegedPod | high | high | false |
| probe-failure | ProbeFailure | medium | medium | false |
| stuck-rollout | StuckRollout | high | medium | false |
| unschedulable-pod | Unschedulable | medium | high | false |
| hpa-misconfiguration | HPAMisconfigured | medium | medium | false |
| config-error | CreateContainerConfigError | high | medium | false |
| node-pressure | NodePressure, DiskPressure, MemoryPressure | high | high | false |
| dns-failure (runbook, no detector) | DNSFailure | medium | medium | false |
