# Fleet mode (multi-cluster) — the open-core → SaaS boundary

KubePilot's CLI and operator are fully local and free. **Fleet mode** is the optional uplink
that turns *"it heals your cluster"* into *"it heals your fleet, and you can see it"* — many
clusters reporting into one control plane, aggregated in a dashboard. The agent stays
open-source; the aggregate view is the product.

## How it works

Each KubePilot (CLI or in-cluster pod) *optionally* reports to a control plane
([`services/control-plane`](../../services/control-plane) in the DevForge monorepo) via
[`kubepilot/uplink.py`](../kubepilot/uplink.py) — stdlib `urllib`, same defensive pattern as
the PR exporter: best-effort, never blocks the loop.

```
 cluster A ─┐
 cluster B ─┼─► POST /v1/k8s/snapshot (health/cost/security, tagged with cluster_id)
 cluster C ─┘        └─► control plane (multi-tenant persistence) ─► fleet dashboard
```

**Off by default.** Nothing is sent unless you set **both** a control-plane `api_url` and a
`cluster_id` — the open-core install never phones home.

```bash
export KUBEPILOT_API_URL=https://your-control-plane
export KUBEPILOT_CLUSTER_ID=prod-eu-1        # this cluster's fleet name
export KUBEPILOT_API_KEY=...                  # optional bearer
kubepilot config                              # → uplink: on
```

In-cluster, set the same in the `kubepilot-config` ConfigMap (`config.toml`) and the token in
the Secret.

## What is reported today

| Event | Endpoint | When |
|---|---|---|
| **Detected incident** + local diagnosis (reason, summary, proposed fix) | `POST /v1/k8s/incidents` | every diagnosis, incl. the *offline* engine — de-duped by signature upstream |
| **Cluster snapshot** (pods healthy/total, cost, waste, security findings, open incidents) | `POST /v1/k8s/snapshot` | every `status` / `loop` pass |
| **Remediation outcome** (action, target, applied/failed) | `POST /v1/k8s/remediate` | after a fix, against the incident's upstream id |

Every incident is cluster-tagged (`cluster_id`), and the returned control-plane id is used to
report the remediation outcome — so a fully **offline**-diagnosed cluster still populates the
fleet view end-to-end. Verified live over HTTP: report incident → snapshot → remediate → the
incident shows `resolved` and cluster-tagged via `GET /v1/k8s/{incidents,overview,audit}`.

## What's NOT wired yet (the next steps to a sellable dashboard)

1. **Dashboard: group by cluster.** `apps/dashboard` renders one cluster today; add a fleet
   overview (per-cluster health, MTTR, incident feed) reading the cluster-tagged data —
   everything it needs is already persisted.
2. **Approve-from-UI.** Approve a queued/PR'd fix from the dashboard → operator executes
   (close the loop the CLI opens). Needs a command channel (the control plane already has
   `WS /stream`).
3. **Auth + billing.** Real login (Clerk), tenant isolation hardening, one paid plan (Stripe).

That sequence — fleet dashboard → approve-from-UI → auth/billing — is the remaining path from
this uplink to a product teams pay for.
