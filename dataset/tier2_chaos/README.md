# Tier 2 — Chaos engineering (real logs from a real cluster)

Don't synthesize the *text* — synthesize the *environment*, then harvest what really
breaks. This produces the most authentic edge cases: real Python tracebacks, real Node
stacks, the kernel OOM-killer firing, real client read-timeouts under a throttled network.

## Quickstart (crash workloads only — no Chaos Mesh needed)

```bash
# 1. spin up a throwaway cluster
kind create cluster --name kubepilot-chaos --config kind-cluster.yaml

# 2. deploy the intentionally-broken workloads
kubectl apply -f workloads.yaml

# 3. give them ~60s to crash, then harvest real logs into data/raw/chaos.jsonl
python -m dataset.tier2_collect --namespace chaos-lab --wait 60

# 4. tear down
kind delete cluster --name kubepilot-chaos
```

`tier2_collect.py` shells `kubectl` (cross-platform — works on Windows), finds pods in
`CrashLoopBackOff` / `Error` / `OOMKilled`, captures `kubectl logs --previous`, tags each
with its `dataset/framework` label, and writes unlabeled RawSamples.

## Full chaos (dependency failure classes)

For `dependency_unavailable`, `db_pool_exhausted`, and latency-driven timeouts you need a
*healthy* dependency that you then break:

```bash
# install Chaos Mesh
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm install chaos-mesh chaos-mesh/chaos-mesh -n chaos-mesh --create-namespace

# deploy a real dependency (label it tier=dependency so the experiments target it),
# point a client workload at it, then inject failure:
kubectl apply -f chaos-experiments.yaml

# harvest while the experiment runs
python -m dataset.tier2_collect --namespace chaos-lab --wait 30
```

For maximum fidelity, deploy **real** application images (a real Spring Boot service, a
real Django app) pointed at the dependency — the throttled/latency network then produces
genuine framework-specific timeout traces instead of toy ones.

## Safety

This is for a **throwaway local kind cluster only**. Never apply `workloads.yaml` or the
chaos experiments to a shared or production cluster.
