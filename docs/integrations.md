# Integrations — show up where your team already looks

KubePilot is **not another dashboard**. It surfaces its state and events in the tools you
already run: Prometheus/Grafana for state, Slack/PagerDuty/webhooks for events. Both are
stdlib-only (no new dependency) and **off by default** — the core stays fully local.

The split is deliberate: **metrics for state you scrape, webhooks for discrete events worth a
ping.** Don't page a human every loop; alert on the metrics, notify on the events.

## Prometheus metrics

The running `loop` serves the Prometheus text format on `metrics_port`:

```bash
KUBEPILOT_METRICS_PORT=9095 kubepilot loop --auto
curl -s localhost:9095/metrics
```

In-cluster it's already wired: [deploy/](../deploy) sets `metrics_port` in the ConfigMap, opens
container port `9095`, and ships a `kubepilot-metrics` Service with the annotation-based scrape
tags. Prometheus-Operator users add a `ServiceMonitor` selecting
`app.kubernetes.io/name: kubepilot`.

Series (labelled `cluster` when a `cluster_id` is set):

| Metric | Type | Meaning |
|---|---|---|
| `kubepilot_cluster_health_score` | gauge | pods healthy / total × 100 |
| `kubepilot_pods_total` / `_healthy` | gauge | scan size |
| `kubepilot_open_incidents` | gauge | unresolved incidents this pass |
| `kubepilot_monthly_cost_usd` / `_waste_usd` | gauge | cost estimate / detected waste |
| `kubepilot_security_findings` | gauge | e.g. privileged pods |
| `kubepilot_remediations_total{outcome}` | counter | fixes applied / failed |
| `kubepilot_prs_opened_total` | counter | GitOps PRs opened |

Example alert — the agent is falling behind:

```yaml
- alert: KubePilotBacklog
  expr: kubepilot_open_incidents > 5
  for: 15m
```

## Event webhooks (Slack / generic)

Fire on discrete transitions — a fix applied, a PR opened, a remediation failed:

```bash
export KUBEPILOT_SLACK_WEBHOOK=https://hooks.slack.com/services/...   # Slack incoming webhook
export KUBEPILOT_WEBHOOK_URL=https://your-endpoint/kubepilot          # generic JSON POST
kubepilot loop --auto
```

- **Slack** gets a human line: `[prod-eu-1] ✓ applied: bump-memory-limit on shop/Pod/cart-api-7c5d9f8b6d-x2k9p (OOMKilled)`.
- **Generic** gets the structured event — POST it to PagerDuty Events API, a Lambda, n8n, etc.:
  ```json
  {"event": "remediation_applied", "cluster": "prod-eu-1",
   "text": "…", "incident": "5da988…", "risk": "low", "approved_by": "policy:auto"}
  ```

Both are best-effort (`urllib`, errors swallowed) — a flaky webhook never slows or breaks the
remediation loop. In-cluster, put the URLs in the `kubepilot-secrets` Secret.

## Where this fits

This is the **integration-first** posture: rather than adopt a new pane of glass, KubePilot's
activity lands in your existing observability + incident tooling. The optional multi-cluster
control-plane uplink ([docs/fleet.md](fleet.md)) is separate and additive — for teams that do
want an aggregated fleet view.
