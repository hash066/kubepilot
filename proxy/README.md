# KubePilot keyless log-RCA proxy

A tiny, stateless service that holds **your** OpenAI-compatible key (Nebius AI Studio now, a
model you host on AWS later) so testers get tier-two AI diagnosis **without a key of their own**.
It implements exactly the endpoint KubePilot's ``remote`` provider calls, so wiring is one env var.

```
KubePilot (remote provider) ──POST /v1/k8s/diagnose-logs──▶  proxy  ──▶  Nebius / your model
        (no key)                 {scrubbed logs}                (your key)   {reason,confidence,culprit}
```

## Run it

```bash
cd proxy
pip install -r requirements.txt
export LLM_API_KEY=nebius_...                       # required — YOUR key (billed to you)
export LLM_BASE_URL=https://api.studio.nebius.ai/v1 # default
export LLM_MODEL=Qwen/Qwen2.5-Coder-7B-Instruct     # or your fine-tune
uvicorn app:app --port 8080
```

Or the container (portable to any host):

```bash
docker build -t kubepilot-proxy .
docker run -p 8080:8080 -e LLM_API_KEY=nebius_... kubepilot-proxy
```

## Point testers at it (no key for them)

```bash
export KUBEPILOT_LOG_PROVIDER=remote
export KUBEPILOT_CLOUD_URL=https://your-proxy.example
kubepilot run          # opaque crashes now get AI diagnosis, billed to you
```

## Spend guards (it bills **your** account — keep these)

| env | default | purpose |
|---|---|---|
| `LLM_API_KEY` | — | your provider key (required) |
| `LLM_BASE_URL` / `LLM_MODEL` | Nebius / Qwen-Coder-7B | which model |
| `RATE_PER_MIN` | `20` | per-tenant requests/min |
| `DAILY_CAP` | `5000` | **global** daily request ceiling — the hard spend stop |
| `MAX_LOG_LINES` | `100` | server-side line cap |

Also: **server-side re-scrub** (JWTs / `password=` / IPs) as defense-in-depth — even a
misconfigured client can't leak secrets through the proxy.

## Hosting

- **Now — Nebius / any container host.** One instance is plenty for a tester cohort; the
  guards above cap cost.
- **Later — AWS (your $10k credits).** The image is stateless and 12-factor, so:
  - **App Runner** — push to ECR, point at the image, set `LLM_API_KEY` — simplest.
  - **ECS Fargate** behind an ALB — when you want autoscaling on request rate.
  - **Lambda** — wrap `app` with [Mangum](https://github.com/jordaneremieff/mangum) for
    scale-to-zero (cheapest at low, bursty tester traffic).
  - Move the key to **AWS Secrets Manager** and, when you self-host the model on the credits
    (vLLM/TGI on GPU), just repoint `LLM_BASE_URL` at it — no code change.

**Efficient by design:** stateless (scale horizontally), `temperature=0` + capped logs +
`response_format=json` (short, deterministic completions = fewer tokens), and the rate/daily
caps bound spend. Add a small in-memory cache keyed by the scrubbed-log fingerprint if repeat
crashes dominate.

## Not part of the CLI

This proxy has its own deps and is **not** in the `kubepilot` wheel — it's the hosted side of
the ``remote`` provider. Tests: `python -m pytest proxy/test_proxy.py` (mocks the model call).
