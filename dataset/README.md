# KubePilot log-RCA dataset pipeline

Training data for the hosted small model behind [`RemoteSLMProvider`](../kubepilot/loganalysis/remote.py) —
the tier-two brain that diagnoses **opaque application crashes** (the ~10% the deterministic
engine can't name from the pod status object).

> The whole bet: an LLM that has only ever seen *its own* clean, synthetic logs overfits to
> that tidiness and chokes on a real 100-line stack trace with an Nginx buffer warning
> spliced into the middle. So we don't ask a model to *write* logs — we **harvest real ones**
> from where software actually breaks, then deliberately wreck them.

## The three acquisition tiers

| Tier | Source | What it gives you | Runs with |
|---|---|---|---|
| **1a** | GitHub issues (`bug`-labeled, big repos) | Real catastrophic edge-case dumps developers paste publicly | `GITHUB_TOKEN` |
| **1b** | Stack Overflow public dump (BigQuery) | Thousands of "why did this crash?" logs + accepted-answer signal | GCP creds |
| **2** | Chaos engineering on a real `kind` cluster | The most authentic logs: real tracebacks, the kernel OOM-killer, throttled-network timeouts | `kind` + `kubectl` |
| **3** | Trash injector (offline) | Augments every real log with realistic noise so the model learns to ignore garbage | nothing |

A closed **[taxonomy](taxonomy.py)** of `reason` labels keeps the labels consistent (the
single biggest quality lever), and the **Claude labeler** emits the strict
`{reason, confidence, culprit_process}` schema via structured outputs.

## The workflow

```
                 ┌─ tier1_github.py ──────┐
   real logs ────┼─ tier1_stackoverflow.py┼──► data/raw/*.jsonl
                 └─ tier2_collect.py ──────┘          │
                                                      ▼
                                              label.py  (Claude → strict JSON, real log)
                                                      │
                                                      ▼  data/labeled/labeled.jsonl
                                                      │
   build.py:  augment (tier3 noise) ──► scrub (kubepilot.loganalysis.scrub) ──► dedup ──► holdout-split
                                                      │
                                                      ▼
                            data/out/{train,eval}.jsonl + dataset_card.json
```

The **scrub** step in `build.py` is the same `prepare_logs` the CLI runs in production
(cap ~100 lines, drop INFO/DEBUG, redact JWT/password/token/IP). Training on the
*post-scrub* distribution is what makes the model robust to real input — and the Tier-3
noise scrub *doesn't* strip (WARN / unrelated ERROR) is the hard distractor we want learned.

## Quickstart

```bash
python -m venv .venv && source .venv/bin/activate     # (Windows: .venv\Scripts\activate)
pip install -r dataset/requirements.txt && pip install -e .

# --- acquire (run any subset; each writes data/raw/*.jsonl) ---
export GITHUB_TOKEN=ghp_...        # Tier 1a
python -m dataset.tier1_github --max-per-repo 40

export GOOGLE_CLOUD_PROJECT=my-proj && gcloud auth application-default login   # Tier 1b
python -m dataset.tier1_stackoverflow --rows 2000 --dry-run   # check bytes, then drop --dry-run

# Tier 2 — see dataset/tier2_chaos/README.md
kind create cluster --name kubepilot-chaos --config dataset/tier2_chaos/kind-cluster.yaml
kubectl apply -f dataset/tier2_chaos/workloads.yaml
python -m dataset.tier2_collect --namespace chaos-lab --wait 60

# --- label (Claude) ---
export ANTHROPIC_API_KEY=...
python -m dataset.label --limit 50      # smoke test, then run without --limit

# --- assemble ---
python -m dataset.build --variants 3 --holdout go,redis
```

Output: `data/out/train.jsonl`, `data/out/eval.jsonl`, and `dataset_card.json` with the
reason/framework distributions. Each training row is:

```json
{"input": ["<scrubbed log line>", "..."], "reason": "db_pool_exhausted",
 "confidence": 88, "culprit_process": "spring:HikariCP", "framework": "spring", ...}
```

## Quality rules baked in

- **Closed taxonomy** ([taxonomy.py](taxonomy.py)) — labels are an enum, enforced by the
  structured-output schema. No free-text drift.
- **Label the real log, train on the noisy one** — the label reflects the genuine crash;
  Tier-3 noise only perturbs the model *input*.
- **Production-matched preprocessing** — `build.py` reuses the CLI's exact `scrub.py`.
- **Dedup by fingerprint** — timestamps/PIDs/hex stripped before hashing, so the same crash
  in 50 issues counts once.
- **Framework-holdout eval** — whole frameworks (default `go,redis`) are reserved for eval,
  so the score measures generalization to a stack the model never trained on. Gate every
  release on this set; if it can't beat a regex baseline on an unseen framework, it's not done.

## Fine-tuning

[`train_colab.py`](train_colab.py) is a ready-to-paste single Colab cell that fine-tunes
`unsloth/Qwen2.5-Coder-1.5B-Instruct` (4-bit, LoRA r16) on these files, watches the
framework-holdout `eval.jsonl` every 10 steps to catch overfitting, and exports a
`q4_k_m` GGUF for the `OllamaLocalProvider`.

It converts each row into a chat example whose user turn **mirrors exactly** what
`RemoteSLMProvider`/`OllamaLocalProvider` send at inference (system + scrubbed log lines)
and whose assistant turn is the strict `{reason, confidence, culprit_process}` JSON — so
the training distribution matches production. Keep the eval holdout untouched as the
release gate; if eval loss rises while train loss falls, the holdout frameworks aren't
generalizing yet.

For other trainers (axolotl, a provider fine-tune API), reuse the same conversion: `input`
→ the runtime prompt, the three label fields → the target JSON.

## Evaluate (the release gate)

[`eval.py`](eval.py) scores **reason accuracy on the framework-holdout set** — the number that
shows the model generalizes to a stack it never trained on — against a regex baseline it must
beat. The model predictors reuse KubePilot's own providers, so the eval measures exactly what
the CLI does at inference.

```bash
python -m dataset.eval --predictor baseline --file dataset/eval_sample.jsonl   # no deps, instant
python -m dataset.eval --predictor openai --holdout go,redis                   # your Nebius model
```

It prints a per-framework table (holdout marked `*`), overall accuracy vs the baseline delta,
and the top confusions — copy those numbers straight into your launch post. **Gate the release
on this:** if the model can't beat the baseline on an unseen framework, it isn't done.

> **Scope:** this is dev tooling for the hosted backend. It is **not** part of the
> stdlib-only `kubepilot` CLI package and is excluded from the published wheel.
