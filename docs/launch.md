# KubePilot launch kit (Show HN)

Everything you need to ship today. Honest framing on purpose — HN rewards substance and
punishes overclaiming.

## The 30-second try path (put this near the top of the post)

```bash
pipx run kubepilot demo        # or: pip install kubepilot && kubepilot demo
```

No cluster, no key, no signup — it runs the full detect → diagnose → fix loop against bundled
broken-workload fixtures.

## Show HN post

**Title** (pick one, keep it plain):
- `Show HN: KubePilot – an AI SRE for Kubernetes that runs in your terminal`
- `Show HN: KubePilot – deterministic-first self-healing for Kubernetes, no shell`

**Body:**

> KubePilot is a CLI that detects Kubernetes incidents (OOMKilled, CrashLoopBackOff,
> ImagePullBackOff, bad HPAs, privileged pods, …), diagnoses the root cause, and applies the
> fix — but with the safety model as the whole point, not an afterthought.
>
> Three things make it different from the "LLM that runs kubectl" tools:
>
> 1. **Deterministic-first.** Twelve detectors and a library of Markdown playbooks you
>    version-control do the work with zero tokens and no network. A model is *opt-in* and only ever sees
>    opaque application crashes — after the logs are scrubbed of secrets.
> 2. **No shell, ever.** Every mutation is a bounded, validated `kubectl` argv from a closed verb
>    allowlist (`delete`/`exec`/`drain` aren't even representable). In-cluster, the RBAC ClusterRole
>    *is* that allowlist. Only the compiler's structured output can auto-apply.
> 3. **Apply low, PR high.** Low-risk fixes auto-apply; medium/high-risk fixes open a GitOps pull
>    request with the declarative patch for a human to merge.
>
> Try it in 30s with no cluster: `pipx run kubepilot demo`. Run it for real with
> `kubepilot run`, or deploy it as a self-healing operator with `kubectl apply -k deploy/`.
>
> It's v0.1 — tested end-to-end on kind in CI, not yet in production, Apache-2.0, stdlib-only core. The AI is bring-your-own
> key (any OpenAI-compatible endpoint; I use Nebius). Feedback very welcome, especially on the
> safety model.
>
> Repo: https://github.com/hash066/kubepilot

## Talking points (for the comments — anticipate these)

- **"Another tool that yolo-runs kubectl from an LLM."** No. The log model only explains; it never produces a command.
  Fixes are typed actions compiled to fixed argv; the verb/target allowlist is enforced in code
  *and* mirrored by the in-cluster RBAC. Anything a model or a raw command string proposes needs a human, and even then a change has to be one of the same five operations. Beyond that only read-only commands run.
- **"LLMs hallucinate — I'm not letting one touch my cluster."** The model only *classifies opaque
  crash logs*; it never picks the action. Structured failures (OOM/ImagePull/ConfigError) never
  reach a model. Its output is strict-validated (pydantic, `extra=forbid`), and any failure degrades
  to the deterministic plan.
- **"Is the AI real or vaporware?"** Opt-in, bring-your-own-key, any OpenAI-compatible endpoint.
  Default is deterministic-only — nothing is sent anywhere unless you configure a key.
- **"Production-ready?"** Be honest: it's v0.1, validated end-to-end on kind, not yet battle-tested
  in prod. The point is the safety model and the zero-token deterministic engine.
- **"Why not the official client / why kubectl?"** Portability: it inherits your existing kubeconfig
  auth (incl. cloud exec plugins) and keeps the core dependency-free.

## Ship runbook (exact order)

```bash
# 0. GATE — must pass before anything ships (needs docker + kind locally)
./deploy/smoke-test.sh

# 1. One-time setup: see docs/releasing.md (PyPI trusted publisher, package visibility)

# 2. Tag the release — fires .github/workflows/release.yml (image to GHCR, package to PyPI)
VERSION="v$(python -c 'import kubepilot; print(kubepilot.__version__)')"
git tag "$VERSION" && git push origin "$VERSION"
```

## The one asset worth 30 minutes: a demo GIF

A terminal recording of `kubepilot demo` at the top of the README is the highest-leverage launch
asset — it shows the whole value in 15 seconds.

```bash
# asciinema (then embed the player), or VHS for a self-contained GIF:
asciinema rec demo.cast -c "kubepilot demo"
# or:  https://github.com/charmbracelet/vhs  → a .tape running `kubepilot demo` → demo.gif
```

Drop `demo.gif` in the repo and reference it under the title in `README.md`.

## Pre-post checklist

- [ ] `./deploy/smoke-test.sh` passes (the gate)
- [ ] `pip install kubepilot` works from a clean machine → `kubepilot demo`
- [ ] GHCR image public; `kubectl apply -k deploy/` pulls and runs
- [ ] CI badge green; LICENSE present; README claims all true
- [ ] Demo GIF embedded
- [ ] Post during a US-morning weekday window; reply fast to the first comments
